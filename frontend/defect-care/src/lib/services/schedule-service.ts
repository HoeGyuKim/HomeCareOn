// ─────────────────────────────────────────────
// 방문 일정 조율
//
// 1. 관리자가 민원 상세에서 배정 업체와 조율한 방문 가능 일정(날짜 + 오전/오후/종일)을 입력해
//    거주자에게 선택 링크(/s/{token})를 문자로 보낸다.
// 2. 거주자가 링크에서 하나를 고르면 방문 일정이 확정되고(민원 상태 '작업 예정'),
//    거주자·업체에 확정 문자를 보낸다.
// 3. 맞는 날이 없으면 거주자가 '가능한 날짜가 없어요'를 눌러 관리자에게 재조율을 요청한다.
// ─────────────────────────────────────────────
import "server-only";
import { DEFECT_LABEL, SCHEDULE_RESPONDABLE, STATUS_LABEL } from "../constants";
import { getRepositories } from "../repositories";
import type { Complaint, ScheduleOffer, VisitPeriod, VisitSlot } from "../types";
import { getComplaintDetail, ServiceError } from "./complaint-service";
import { withLock } from "./lock";
import { sendSms } from "./sms";

export const MAX_SLOTS = 5;
export const OFFER_FROM_DAYS = 1; // 내일부터
export const OFFER_TO_DAYS = 60; // 두 달 뒤까지
const LINK_TTL_DAYS = 7;

export const PERIOD_LABEL: Record<VisitPeriod, string> = {
  AM: "오전 (9~12시)",
  PM: "오후 (13~18시)",
  ALLDAY: "종일 (시간 협의)",
};

// ── 날짜 (한국 날짜 문자열 YYYY-MM-DD 로만 다룸) ──

export const todayKst = () => new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul" }).format(new Date());

export function addDays(ymd: string, days: number): string {
  const [y, m, d] = ymd.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}

const WEEKDAYS = "일월화수목금토";
export function slotLabel(s: VisitSlot): string {
  const [, m, d] = s.date.split("-").map(Number);
  const w = WEEKDAYS[new Date(`${s.date}T00:00:00Z`).getUTCDay()];
  return `${m}월 ${d}일 (${w}) ${PERIOD_LABEL[s.period]}`;
}

const sameSlot = (a: VisitSlot, b: VisitSlot) => a.date === b.date && a.period === b.period;

function newToken(): string {
  return Buffer.from(crypto.getRandomValues(new Uint8Array(9))).toString("base64url"); // 12자
}

const maskName = (n: string) => (n.length <= 2 ? n[0] + "*" : n[0] + "*".repeat(n.length - 2) + n.at(-1));

/**
 * 민원 내용에서 시설물 이름. 대화 엔진은 '[1단지 3동] / [화장실 > 세면기 > 배수트랩,배수관] / …' 형식으로 넣으므로
 * 앞쪽 [ ] 묶음 중 단지·동 표시('[1단지 3동]')는 건너뛰고 기준표 항목 경로의 마지막 이름을 쓴다.
 */
export function facilityOf(c: Pick<Complaint, "description" | "defectType">): string {
  for (const m of c.description.matchAll(/\[([^\]]+)\]/g)) {
    const inner = m[1].trim();
    if (/^\d+단지(\s*\d+동)?$/.test(inner)) continue;
    const name = inner.split(" > ").at(-1)!.trim();
    // 천장에서 물이 새는데 기준표 항목이 '도배지'인 경우처럼, 누수 건은 거주자가 말한 위치로 '천장 누수'라고 부른다
    if (c.defectType === "LEAK_PIPE" && !LEAK_ITEM.test(inner)) return leakLabel(c.description);
    if (name) return name;
  }
  return c.defectType === "LEAK_PIPE" ? leakLabel(c.description) : DEFECT_LABEL[c.defectType];
}

const LEAK_ITEM = /배관|배수|급수|급탕|수전|누수|방수|트랩|변기|세면|욕조|샤워|씽크|싱크/;
const LEAK_PLACE: [RegExp, string][] = [
  [/천장|천정|윗집|위층/, "천장"],
  [/벽/, "벽"],
  [/바닥/, "바닥"],
  [/베란다|발코니/, "베란다"],
  [/욕실|화장실/, "욕실"],
  [/주방|부엌/, "주방"],
  [/창문|창틀|샷시|새시/, "창문"],
];

function leakLabel(description: string): string {
  // 기준표 경로([ ... ])는 빼고 거주자 말에서 위치를 찾는다
  const said = description.replace(/\[[^\]]*\]/g, " ");
  const place = LEAK_PLACE.find(([re]) => re.test(said))?.[1];
  return place ? `${place} 누수` : "누수";
}

function history(c: Complaint, note: string, actor: "ADMIN" | "SYSTEM", status = c.status) {
  return [...c.history, { at: new Date().toISOString(), status, note, actor }];
}

// ── 1. 관리자: 방문 가능 일정 문자 발송 ──

export async function sendScheduleOffer(id: string, rawSlots: unknown, baseUrl: string) {
  return withLock(`complaint:${id}`, () => sendScheduleOfferUnlocked(id, rawSlots, baseUrl));
}

async function sendScheduleOfferUnlocked(id: string, rawSlots: unknown, baseUrl: string) {
  const { complaints, contractors } = getRepositories();
  const c = await complaints.get(id);
  if (!c) throw new ServiceError("민원을 찾을 수 없습니다.", 404);
  if (!SCHEDULE_RESPONDABLE.includes(c.status))
    throw new ServiceError(`'${STATUS_LABEL[c.status]}' 상태에서는 방문 일정을 보낼 수 없습니다. (업체 배정·작업 예정 단계에서만 가능)`);
  if (!c.contractorId) throw new ServiceError("업체를 먼저 배정한 뒤, 업체와 조율한 일정을 보내 주세요.");

  if (!Array.isArray(rawSlots) || rawSlots.length === 0) throw new ServiceError("방문 가능 일정을 1개 이상 입력하세요.");
  if (rawSlots.length > MAX_SLOTS) throw new ServiceError(`방문 가능 일정은 최대 ${MAX_SLOTS}개까지 보낼 수 있습니다.`);
  const from = addDays(todayKst(), OFFER_FROM_DAYS);
  const to = addDays(todayKst(), OFFER_TO_DAYS);
  const slots: VisitSlot[] = [];
  for (const raw of rawSlots as Partial<VisitSlot>[]) {
    const date = String(raw?.date ?? "");
    const period = raw?.period as VisitPeriod;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || date < from || date > to)
      throw new ServiceError(`${date || "(빈 날짜)"}: 내일(${from})부터 ${to} 사이 날짜만 보낼 수 있습니다.`);
    if (!(period in PERIOD_LABEL)) throw new ServiceError(`${date}: 시간대를 선택하세요.`);
    if (slots.some((s) => sameSlot(s, { date, period }))) throw new ServiceError(`${slotLabel({ date, period })}: 같은 일정이 중복되었습니다.`);
    slots.push({ date, period });
  }
  slots.sort((a, b) => (a.date + a.period).localeCompare(b.date + b.period));

  const token = newToken();
  const link = `${baseUrl.replace(/\/$/, "")}/s/${token}`;
  const smsText = [
    `[SH 시설물 접수] ${c.receiptNo}`,
    `${c.apartmentName} ${c.building}동 ${c.unit}호 ${facilityOf(c)} 방문 점검 가능 일정입니다.`,
    `아래 링크에서 편하신 일정을 고르고 참고할 수 있는 현장 사진도 함께 첨부해 주세요.`,
    link,
  ].join("\n");
  const now = new Date();
  const offer: ScheduleOffer = {
    token,
    slots,
    status: "SENT",
    chosen: null,
    sentAt: now.toISOString(),
    respondedAt: null,
    expiresAt: new Date(now.getTime() + LINK_TTL_DAYS * 86_400_000).toISOString(),
    link,
    smsText,
  };
  const contractor = await contractors.get(c.contractorId);
  // 저장이 끝난 뒤 문자를 보낸다 (저장 실패 시 거주자가 열리지 않는 링크를 받지 않도록)
  const saved = await complaints.update(id, {
    scheduleOffer: offer, // 새로 보내면 이전 링크는 무효
    updatedAt: offer.sentAt,
    history: history(
      c,
      `방문 가능 일정 ${slots.length}개 문자 발송 (${contractor?.name ?? "배정 업체"}와 조율): ${slots.map(slotLabel).join(", ")}`,
      "ADMIN",
    ),
  });
  if (!saved) throw new ServiceError("방문 일정을 저장하지 못했습니다. 다시 시도해 주세요.", 500);
  await sendSms(c.phone, smsText);
  return getComplaintDetail(id);
}

// ── 2·3. 거주자: 링크에서 선택 / 가능한 날 없음 ──

async function findByToken(token: string): Promise<Complaint> {
  const all = await getRepositories().complaints.list();
  const c = all.find((x) => x.scheduleOffer?.token === token);
  if (!c?.scheduleOffer) throw new ServiceError("링크가 올바르지 않거나 새 일정이 다시 발송되었습니다. 가장 최근에 받은 문자를 확인해 주세요.", 404);
  return c;
}

function expired(o: ScheduleOffer) {
  return o.status === "SENT" && Date.parse(o.expiresAt) < Date.now();
}

/** 거주자 화면에 보여 줄 내용 (이름 일부 가림) */
export async function getPublicSchedule(token: string) {
  const c = await findByToken(token);
  const o = c.scheduleOffer!;
  const contractor = c.contractorId ? await getRepositories().contractors.get(c.contractorId) : null;
  return {
    status: expired(o) ? ("EXPIRED" as const) : o.status,
    receiptNo: c.receiptNo,
    apartmentName: c.apartmentName,
    building: c.building,
    unit: c.unit,
    complainantName: maskName(c.complainantName),
    facility: facilityOf(c),
    contractorName: contractor?.name ?? null,
    slots: o.slots.map((s) => ({ ...s, label: slotLabel(s) })),
    chosen: o.chosen ? { ...o.chosen, label: slotLabel(o.chosen) } : null,
    photos: c.photos ?? [],
  };
}

function mergePhotos(existing: string[], incoming: unknown): { photos: string[]; added: number } {
  if (!Array.isArray(incoming) || incoming.length === 0) return { photos: existing, added: 0 };
  const valid = incoming.filter(
    (x): x is string => typeof x === "string" && (x.startsWith("data:image/") || /^https?:\/\//.test(x)),
  );
  const merged = [...existing];
  let added = 0;
  for (const url of valid) {
    if (merged.length >= 5) break;
    if (!merged.includes(url)) {
      merged.push(url);
      added++;
    }
  }
  return { photos: merged, added };
}

/** 링크로 응답할 수 있는지. 민원이 이미 작업 중·완료됐거나 접수 단계로 돌아갔으면 옛 링크로 일정을 바꿀 수 없다 */
async function respondable(token: string) {
  const c = await findByToken(token);
  const o = c.scheduleOffer!;
  if (expired(o)) throw new ServiceError("링크 유효기간(7일)이 지났습니다. 접수센터로 연락해 주세요.", 410);
  if (!SCHEDULE_RESPONDABLE.includes(c.status))
    throw new ServiceError(`이 접수 건은 현재 '${STATUS_LABEL[c.status]}' 상태라 링크로 일정을 바꿀 수 없습니다. 접수센터로 연락해 주세요.`, 409);
  if (o.status === "CHOSEN") throw new ServiceError(`이미 방문 일정이 확정되었습니다: ${slotLabel(o.chosen!)}`, 409);
  if (o.status === "DECLINED") throw new ServiceError("이미 '가능한 날짜 없음'으로 응답하셨습니다. 담당 직원이 다시 연락드립니다.", 409);
  return { c, o };
}

/** 토큰의 민원 단위로 잠그고 실행한다: '선택'을 두 번 눌러도 두 번째는 '이미 확정' 응답을 받는다 */
async function withTokenLock<T>(token: string, fn: () => Promise<T>): Promise<T> {
  const c = await findByToken(token);
  return withLock(`complaint:${c.id}`, fn);
}

export async function chooseSlot(token: string, index: unknown, incomingPhotos?: unknown) {
  return withTokenLock(token, () => chooseSlotUnlocked(token, index, incomingPhotos));
}

async function chooseSlotUnlocked(token: string, index: unknown, incomingPhotos?: unknown) {
  const { c, o } = await respondable(token);
  const i = Number(index);
  if (!Number.isInteger(i) || i < 0 || i >= o.slots.length) throw new ServiceError("방문 일정을 하나 골라 주세요.");
  const slot = o.slots[i];
  const { complaints, contractors } = getRepositories();
  const contractor = c.contractorId ? await contractors.get(c.contractorId) : null;
  const ts = new Date().toISOString();
  const { photos, added } = mergePhotos(c.photos ?? [], incomingPhotos);
  const photoNote = added > 0 ? ` · 현장 사진 ${added}장 첨부` : "";

  await complaints.update(c.id, {
    scheduleOffer: { ...o, status: "CHOSEN", chosen: slot, respondedAt: ts },
    status: "SCHEDULED",
    photos,
    updatedAt: ts,
    history: history(c, `거주자 방문 일정 선택 → 확정: ${slotLabel(slot)} (문자 링크${photoNote})`, "SYSTEM", "SCHEDULED"),
  });
  await sendSms(
    c.phone,
    `[SH 시설물 접수] ${c.receiptNo}\n방문 일정이 확정되었습니다: ${slotLabel(slot)}` +
      (contractor ? `\n방문 업체: ${contractor.name} (${contractor.phone})` : ""),
  );
  if (contractor) {
    await sendSms(
      contractor.phone,
      `[방문 일정 확정] ${c.receiptNo}\n${slotLabel(slot)}\n${c.apartmentName} ${c.building}동 ${c.unit}호 · ${c.complainantName} ${c.phone}\n${c.description}`,
    );
  }
  return getPublicSchedule(token);
}

export async function declineSlots(token: string, incomingPhotos?: unknown) {
  return withTokenLock(token, () => declineSlotsUnlocked(token, incomingPhotos));
}

async function declineSlotsUnlocked(token: string, incomingPhotos?: unknown) {
  const { c, o } = await respondable(token);
  const ts = new Date().toISOString();
  const { photos, added } = mergePhotos(c.photos ?? [], incomingPhotos);
  const photoNote = added > 0 ? ` (현장 사진 ${added}장 첨부)` : "";
  await getRepositories().complaints.update(c.id, {
    scheduleOffer: { ...o, status: "DECLINED", respondedAt: ts },
    photos,
    updatedAt: ts,
    history: history(c, `거주자: 보낸 일정 중 가능한 날짜 없음 → 업체와 재조율 필요${photoNote}`, "SYSTEM"),
  });
  return getPublicSchedule(token);
}

export async function attachSchedulePhotos(token: string, incomingPhotos: unknown) {
  return withTokenLock(token, () => attachSchedulePhotosUnlocked(token, incomingPhotos));
}

async function attachSchedulePhotosUnlocked(token: string, incomingPhotos: unknown) {
  const c = await findByToken(token);
  if (expired(c.scheduleOffer!)) throw new ServiceError("링크 유효기간(7일)이 지났습니다. 접수센터로 연락해 주세요.", 410);
  if (c.status === "COMPLETED") throw new ServiceError("처리 완료된 접수 건이라 사진을 더 올릴 수 없습니다.", 409);
  const { photos, added } = mergePhotos(c.photos ?? [], incomingPhotos);
  if (added === 0) throw new ServiceError("추가할 현장 사진을 선택해 주세요. (최대 5장)");
  const ts = new Date().toISOString();
  await getRepositories().complaints.update(c.id, {
    photos,
    updatedAt: ts,
    history: history(c, `거주자 현장 사진 ${added}장 추가 첨부 (문자 링크)`, "SYSTEM"),
  });
  return getPublicSchedule(token);
}
