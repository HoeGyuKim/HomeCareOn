// ─────────────────────────────────────────────
// 민원 처리 서비스 (업무 흐름 오케스트레이션)
//   접수 저장 → 자동 업체 배정 → 업체 전달 → 상태 관리
// ─────────────────────────────────────────────
import "server-only";
import { DEFECT_TYPES, STATUS_LABEL, STATUS_TRANSITIONS } from "../constants";
import { findApartment } from "../mock-data";
import { getRepositories } from "../repositories";
import type {
  AssignmentResult,
  Complaint,
  ComplaintFilter,
  ComplaintHistory,
  ComplaintInput,
  ComplaintStatus,
  DashboardStats,
  DefectType,
  DistrictStat,
} from "../types";
import { DISTRICT_NAMES } from "../seoul";
import { withLock } from "./lock";
import { formatPhone, isValidPhone, nameProblem, normalizeDongHo, normalizeName } from "../normalize";
import { selectContractor } from "./assignment";
import { sendToContractor } from "./notification";

const now = () => new Date().toISOString();

export class ServiceError extends Error {
  constructor(message: string, public status = 400) {
    super(message);
  }
}

/** 이름·동호수·전화번호 띄어쓰기/형식 정리 후 검증 (접수 대기 생성 시에도 미리 검사) */
export function normalizeAndValidate(raw: ComplaintInput): ComplaintInput {
  const input: ComplaintInput = {
    ...raw,
    complainantName: normalizeName(raw.complainantName ?? ""),
    phone: raw.phone ? formatPhone(raw.phone) : "",
    building: normalizeDongHo(raw.building ?? ""),
    unit: normalizeDongHo(raw.unit ?? ""),
  };

  const missing: string[] = [];
  if (!input.complainantName) missing.push("민원인 이름");
  if (!input.phone) missing.push("전화번호");
  if (!input.apartmentName?.trim()) missing.push("아파트명");
  if (!input.building) missing.push("동");
  if (!input.unit) missing.push("호수");
  if (!input.description?.trim()) missing.push("상세 민원 내용");
  if (!DEFECT_TYPES.some((d) => d.value === input.defectType)) missing.push("하자 유형");
  if (missing.length) throw new ServiceError(`필수 항목이 누락되었습니다: ${missing.join(", ")}`);

  const nameErr = nameProblem(input.complainantName);
  if (nameErr) throw new ServiceError(nameErr);
  if (!isValidPhone(input.phone)) throw new ServiceError("전화번호 형식이 올바르지 않습니다. (예: 010-1234-5678)");
  if ((input.photos?.length ?? 0) > 5) throw new ServiceError("사진은 최대 5장까지 첨부할 수 있습니다.");
  return input;
}

export async function listComplaints(filter?: ComplaintFilter) {
  return getRepositories().complaints.list(filter);
}

export async function createComplaint(rawInput: ComplaintInput, opts: { autoAssign?: boolean } = {}) {
  const input = normalizeAndValidate(rawInput);
  const { complaints } = getRepositories();
  const apt = findApartment(input.apartmentName);
  const ts = now();
  const actor = input.channel === "PHONE_AI" ? "AI" : "ADMIN";

  const created = await complaints.create({
    receivedAt: ts,
    complainantName: input.complainantName,
    phone: input.phone,
    apartmentName: apt?.name ?? input.apartmentName.trim(),
    region: input.region?.trim() || apt?.region || "",
    building: input.building,
    unit: input.unit,
    defectType: input.defectType,
    description: input.description.trim(),
    urgency: input.urgency ?? "NORMAL",
    photos: input.photos ?? [],
    contractorId: null,
    status: "RECEIVED",
    channel: input.channel ?? "MANUAL",
    callTranscript: input.callTranscript ?? null,
    aiSummary: input.aiSummary ?? null,
    scheduleOffer: null,
    history: [
      { at: ts, status: "RECEIVED", note: actor === "AI" ? "AI 전화 접수" : "관리자 직접 접수", actor },
    ],
    updatedAt: ts,
  });

  if (opts.autoAssign === false) return { complaint: created, assignment: null };
  return autoAssign(created.id);
}

/** 자동 배정 실행 (재배정 버튼에서도 사용) */
export async function autoAssign(id: string): Promise<{ complaint: Complaint; assignment: AssignmentResult }> {
  return withLock(`complaint:${id}`, () => autoAssignUnlocked(id));
}

/** 업체가 바뀌면 이전 업체와 조율해 보낸 일정 링크는 더 이상 쓸 수 없다 (새 업체와 다시 조율해 보내야 함) */
function offerResetNote(c: Complaint, nextContractorId: string | null): string | null {
  if (!c.scheduleOffer || c.contractorId === nextContractorId) return null;
  return c.scheduleOffer.status === "SENT"
    ? "업체 변경으로 이전에 보낸 방문 일정 링크 무효 → 새 업체와 조율해 다시 발송 필요"
    : "업체 변경으로 이전 방문 일정 해제 → 새 업체와 조율해 다시 발송 필요";
}

async function autoAssignUnlocked(id: string): Promise<{ complaint: Complaint; assignment: AssignmentResult }> {
  const { complaints, contractors } = getRepositories();
  const c = await complaints.get(id);
  if (!c) throw new ServiceError("민원을 찾을 수 없습니다.", 404);

  const result = selectContractor(
    c.defectType,
    c.region,
    await contractors.list(),
    await complaints.countActiveByContractor(),
  );
  const ts = now();

  if (!result.contractor) {
    const reset = offerResetNote(c, null);
    const updated = await complaints.update(id, {
      status: "PENDING_REVIEW",
      contractorId: null,
      ...(reset ? { scheduleOffer: null } : {}),
      updatedAt: ts,
      history: [
        ...c.history,
        { at: ts, status: "PENDING_REVIEW", note: result.reason, actor: "SYSTEM" },
        ...(reset ? [{ at: ts, status: "PENDING_REVIEW" as ComplaintStatus, note: reset, actor: "SYSTEM" as const }] : []),
      ],
    });
    return { complaint: updated!, assignment: result };
  }

  const sent = await sendToContractor(c, result.contractor);
  const reset = offerResetNote(c, result.contractor.id);
  const history: ComplaintHistory[] = [
    ...c.history,
    { at: ts, status: "ASSIGNED", note: `자동 배정: ${result.reason}`, actor: "SYSTEM" },
    { at: ts, status: "ASSIGNED", note: `업체 전달 완료 → ${sent.channels.join(", ")}`, actor: "SYSTEM" },
    ...(reset ? [{ at: ts, status: "ASSIGNED" as ComplaintStatus, note: reset, actor: "SYSTEM" as const }] : []),
  ];
  const updated = await complaints.update(id, {
    status: "ASSIGNED",
    contractorId: result.contractor.id,
    ...(reset ? { scheduleOffer: null } : {}),
    updatedAt: ts,
    history,
  });
  return { complaint: updated!, assignment: result };
}

/** 관리자 수동 배정 */
export async function assignManually(id: string, contractorId: string) {
  return withLock(`complaint:${id}`, () => assignManuallyUnlocked(id, contractorId));
}

async function assignManuallyUnlocked(id: string, contractorId: string) {
  const { complaints, contractors } = getRepositories();
  const c = await complaints.get(id);
  if (!c) throw new ServiceError("민원을 찾을 수 없습니다.", 404);
  const ctr = await contractors.get(contractorId);
  if (!ctr) throw new ServiceError("업체를 찾을 수 없습니다.", 404);

  const sent = await sendToContractor(c, ctr);
  const ts = now();
  const reset = offerResetNote(c, contractorId);
  return complaints.update(id, {
    status: "ASSIGNED",
    contractorId,
    ...(reset ? { scheduleOffer: null } : {}),
    updatedAt: ts,
    history: [
      ...c.history,
      { at: ts, status: "ASSIGNED", note: `관리자 수동 배정: ${ctr.name}`, actor: "ADMIN" },
      { at: ts, status: "ASSIGNED", note: `업체 전달 완료 → ${sent.channels.join(", ")}`, actor: "SYSTEM" },
      ...(reset ? [{ at: ts, status: "ASSIGNED" as ComplaintStatus, note: reset, actor: "SYSTEM" as const }] : []),
    ],
  });
}

export async function changeStatus(id: string, status: ComplaintStatus, note?: string) {
  return withLock(`complaint:${id}`, () => changeStatusUnlocked(id, status, note));
}

async function changeStatusUnlocked(id: string, status: ComplaintStatus, note?: string) {
  const { complaints } = getRepositories();
  const c = await complaints.get(id);
  if (!c) throw new ServiceError("민원을 찾을 수 없습니다.", 404);
  if (!(status in STATUS_LABEL)) throw new ServiceError("올바르지 않은 상태값입니다.");
  if (status === c.status) throw new ServiceError(`이미 '${STATUS_LABEL[status]}' 상태입니다.`);
  if (!STATUS_TRANSITIONS[c.status].includes(status)) {
    const allowed = STATUS_TRANSITIONS[c.status].map((x) => `'${STATUS_LABEL[x]}'`).join(", ");
    throw new ServiceError(
      `'${STATUS_LABEL[c.status]}'에서 '${STATUS_LABEL[status]}'(으)로는 바꿀 수 없습니다. 가능한 단계: ${allowed}`,
    );
  }
  if (["ASSIGNED", "SCHEDULED", "IN_PROGRESS", "COMPLETED"].includes(status) && !c.contractorId)
    throw new ServiceError("업체가 배정되지 않은 민원은 해당 상태로 변경할 수 없습니다. 먼저 업체를 배정하세요.");

  const ts = now();
  const entries: ComplaintHistory[] = [
    { at: ts, status, note: note?.trim() || `상태 변경: ${STATUS_LABEL[c.status]} → ${STATUS_LABEL[status]}`, actor: "ADMIN" },
  ];
  const patch: Partial<Complaint> = { status, updatedAt: ts };
  // 접수 단계로 되돌리면 배정·일정을 비운다 (남겨 두면 옛 업체에 일정 확정 문자가 갈 수 있음)
  if ((status === "RECEIVED" || status === "PENDING_REVIEW") && (c.contractorId || c.scheduleOffer)) {
    patch.contractorId = null;
    patch.scheduleOffer = null;
    entries.push({ at: ts, status, note: "접수 단계로 되돌림 → 업체 배정·방문 일정 해제", actor: "SYSTEM" });
  }
  // '작업 예정' → '업체 배정'(재조율)이면 확정된 일정을 풀고 새 일정을 보내게 한다
  if (status === "ASSIGNED" && c.status === "SCHEDULED" && c.scheduleOffer) {
    patch.scheduleOffer = null;
    entries.push({ at: ts, status, note: "방문 일정 재조율 → 확정 일정 해제, 새 일정 발송 필요", actor: "SYSTEM" });
  }
  return complaints.update(id, { ...patch, history: [...c.history, ...entries] });
}

export interface ComplaintInfoPatch {
  complainantName?: string;
  phone?: string;
  apartmentName?: string;
  region?: string;
  building?: string;
  unit?: string;
}

/** 관리자 민원 기본정보(성함·연락처·단지·지역·동·호수) 수정 */
export async function updateComplaintInfo(id: string, raw: ComplaintInfoPatch) {
  const { complaints } = getRepositories();
  const c = await complaints.get(id);
  if (!c) throw new ServiceError("민원을 찾을 수 없습니다.", 404);

  const complainantName = raw.complainantName !== undefined ? normalizeName(raw.complainantName) : c.complainantName;
  const phone = raw.phone !== undefined ? formatPhone(raw.phone) : c.phone;
  const building = raw.building !== undefined ? normalizeDongHo(raw.building) : c.building;
  const unit = raw.unit !== undefined ? normalizeDongHo(raw.unit) : c.unit;
  const rawApt = raw.apartmentName !== undefined ? raw.apartmentName.trim() : c.apartmentName;

  if (!complainantName) throw new ServiceError("민원인 이름을 입력해 주세요.");
  const nameErr = nameProblem(complainantName);
  if (nameErr) throw new ServiceError(nameErr);
  if (!isValidPhone(phone)) throw new ServiceError("전화번호 형식이 올바르지 않습니다. (예: 010-1234-5678)");
  if (!rawApt) throw new ServiceError("단지명을 입력해 주세요.");
  if (!building || !unit) throw new ServiceError("동과 호수를 입력해 주세요.");

  const matchedApt = findApartment(rawApt);
  const apartmentName = matchedApt?.name ?? rawApt;
  const region =
    raw.apartmentName !== undefined && raw.apartmentName.trim() !== c.apartmentName && matchedApt?.region
      ? raw.region?.trim() || matchedApt.region
      : raw.region !== undefined
        ? raw.region.trim()
        : c.region || matchedApt?.region || "";

  const changes: string[] = [];
  if (complainantName !== c.complainantName) changes.push(`성함(${complainantName})`);
  if (phone !== c.phone) changes.push(`연락처(${phone})`);
  if (apartmentName !== c.apartmentName) changes.push(`단지(${apartmentName})`);
  if (region !== c.region) changes.push(`지역(${region || "미확인"})`);
  if (building !== c.building || unit !== c.unit) changes.push(`동·호수(${building}동 ${unit}호)`);
  if (changes.length === 0) return c;

  const ts = now();
  return complaints.update(id, {
    complainantName,
    phone,
    apartmentName,
    region,
    building,
    unit,
    updatedAt: ts,
    history: [
      ...c.history,
      { at: ts, status: c.status, note: `접수 정보 수정: ${changes.join(", ")}`, actor: "ADMIN" },
    ],
  });
}

export async function getComplaintDetail(id: string) {
  const { complaints, contractors } = getRepositories();
  const c = await complaints.get(id);
  if (!c) return null;
  const all = await contractors.list();
  const preview = selectContractor(c.defectType, c.region, all, await complaints.countActiveByContractor());
  return {
    complaint: c,
    contractor: c.contractorId ? all.find((x) => x.id === c.contractorId) ?? null : null,
    recommendation: preview,
    contractors: all,
  };
}

export async function getStats(): Promise<DashboardStats> {
  const all = await getRepositories().complaints.list();
  const count = (...s: ComplaintStatus[]) => all.filter((c) => s.includes(c.status)).length;
  const byDefectType = Object.fromEntries(DEFECT_TYPES.map((d) => [d.value, 0])) as Record<DefectType, number>;
  for (const c of all) byDefectType[c.defectType] += 1;

  const byDistrict: DistrictStat[] = DISTRICT_NAMES.map((district) => {
    const rows = all.filter((c) => c.region === district);
    const completed = rows.filter((c) => c.status === "COMPLETED").length;
    const waiting = rows.filter((c) => c.status === "RECEIVED" || c.status === "PENDING_REVIEW").length;
    return {
      district,
      total: rows.length,
      completed,
      waiting,
      inProgress: rows.length - completed - waiting,
      rate: rows.length ? completed / rows.length : null,
    };
  });

  return {
    byDistrict,
    total: all.length,
    waiting: count("RECEIVED", "PENDING_REVIEW"),
    assigned: count("ASSIGNED", "SCHEDULED"),
    inProgress: count("IN_PROGRESS"),
    completed: count("COMPLETED"),
    pendingReview: count("PENDING_REVIEW"),
    byDefectType,
  };
}
