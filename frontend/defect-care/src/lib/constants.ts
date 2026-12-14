import type { ComplaintStatus, DefectType, Urgency } from "./types";

export const DEFECT_TYPES: { value: DefectType; label: string }[] = [
  { value: "LEAK_PIPE", label: "누수 및 배관" },
  { value: "ELECTRIC", label: "전기 및 조명" },
  { value: "DOOR_WINDOW", label: "도어 및 창호" },
  { value: "HVAC", label: "난방 및 냉방" },
  { value: "WALL_FLOOR", label: "벽체 및 바닥" },
  { value: "COMMON", label: "공용시설" },
  { value: "ETC", label: "기타" },
];

export const DEFECT_LABEL: Record<DefectType, string> = Object.fromEntries(
  DEFECT_TYPES.map((d) => [d.value, d.label]),
) as Record<DefectType, string>;

/** 진행 단계 순서 (관리자 확인 대기는 '접수' 단계의 분기) */
export const STATUS_FLOW: ComplaintStatus[] = [
  "RECEIVED",
  "ASSIGNED",
  "SCHEDULED",
  "IN_PROGRESS",
  "COMPLETED",
];

/**
 * 관리자가 '처리 상태 변경'으로 옮길 수 있는 상태.
 * 앞으로는 단계를 건너뛸 수 있고, 뒤로는 한 단계(재조율·재작업)만 돌아갈 수 있다.
 * 처리 완료 → 접수처럼 처음으로 되돌리면 배정 업체·일정 링크가 남아 꼬이므로 막는다.
 */
export const STATUS_TRANSITIONS: Record<ComplaintStatus, ComplaintStatus[]> = {
  RECEIVED: ["PENDING_REVIEW", "ASSIGNED"],
  PENDING_REVIEW: ["RECEIVED", "ASSIGNED"],
  ASSIGNED: ["SCHEDULED", "IN_PROGRESS", "PENDING_REVIEW"],
  SCHEDULED: ["IN_PROGRESS", "COMPLETED", "ASSIGNED"],
  IN_PROGRESS: ["COMPLETED", "SCHEDULED"],
  COMPLETED: ["IN_PROGRESS"],
};

/** 거주자가 방문 일정 링크로 응답할 수 있는 민원 상태 (업체 배정 후 ~ 작업 시작 전) */
export const SCHEDULE_RESPONDABLE: ComplaintStatus[] = ["ASSIGNED", "SCHEDULED"];

export const STATUSES: { value: ComplaintStatus; label: string }[] = [
  { value: "RECEIVED", label: "접수" },
  { value: "PENDING_REVIEW", label: "관리자 확인 대기" },
  { value: "ASSIGNED", label: "업체 배정" },
  { value: "SCHEDULED", label: "작업 예정" },
  { value: "IN_PROGRESS", label: "작업 중" },
  { value: "COMPLETED", label: "처리 완료" },
];

export const STATUS_LABEL: Record<ComplaintStatus, string> = Object.fromEntries(
  STATUSES.map((s) => [s.value, s.label]),
) as Record<ComplaintStatus, string>;

export const STATUS_STYLE: Record<ComplaintStatus, string> = {
  RECEIVED: "bg-slate-100 text-slate-700 ring-slate-200",
  PENDING_REVIEW: "bg-amber-50 text-amber-700 ring-amber-200",
  ASSIGNED: "bg-blue-50 text-blue-700 ring-blue-200",
  SCHEDULED: "bg-indigo-50 text-indigo-700 ring-indigo-200",
  IN_PROGRESS: "bg-violet-50 text-violet-700 ring-violet-200",
  COMPLETED: "bg-emerald-50 text-emerald-700 ring-emerald-200",
};

export const URGENCIES: { value: Urgency; label: string }[] = [
  { value: "EMERGENCY", label: "긴급" },
  { value: "HIGH", label: "높음" },
  { value: "NORMAL", label: "보통" },
  { value: "LOW", label: "낮음" },
];

export const URGENCY_LABEL: Record<Urgency, string> = Object.fromEntries(
  URGENCIES.map((u) => [u.value, u.label]),
) as Record<Urgency, string>;

export const URGENCY_STYLE: Record<Urgency, string> = {
  EMERGENCY: "bg-red-600 text-white ring-red-600",
  HIGH: "bg-orange-50 text-orange-700 ring-orange-200",
  NORMAL: "bg-slate-50 text-slate-600 ring-slate-200",
  LOW: "bg-white text-slate-500 ring-slate-200",
};

export const URGENCY_RANK: Record<Urgency, number> = {
  EMERGENCY: 0,
  HIGH: 1,
  NORMAL: 2,
  LOW: 3,
};

export const URGENCY_CRITERIA: { value: Urgency; label: string; badgeClass: string; criteria: string }[] = [
  {
    value: "EMERGENCY",
    label: "긴급",
    badgeClass: "bg-red-600 text-white",
    criteria: "가스 냄새·누출, 누전·감전·스파크·타는 냄새·연기, 큰 누수(쏟아짐·넘침·계속 샘), 천장·윗집에서 새는 물, 전기 설비(전등·콘센트·분전반) 근처 누수, 갇힘, 세대 전체 정전",
  },
  {
    value: "HIGH",
    label: "높음",
    badgeClass: "bg-orange-100 text-orange-800",
    criteria: "그 밖의 누수(수전·배관·세면대 등에서 물 샘·고임), 난방·온수 불량, 부분 정전, 문·창문 잠금·열림 불량, 변기 막힘",
  },
  {
    value: "NORMAL",
    label: "보통",
    badgeClass: "bg-slate-100 text-slate-700",
    criteria: "전등·문짝·타일·도배 등 즉시 위험하지 않은 일반 시설물 수선",
  },
  {
    value: "LOW",
    label: "낮음",
    badgeClass: "bg-white text-slate-600 ring-1 ring-slate-200",
    criteria: "단순 점검·미관 개선 등 시급성이 낮은 건 (관리자 수동 지정)",
  },
];
