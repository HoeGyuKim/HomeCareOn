import type { NextRequest } from "next/server";
import { errorResponse, readJson } from "@/lib/api-helpers";
import { ServiceError } from "@/lib/services/complaint-service";
import { attachSchedulePhotos, chooseSlot, declineSlots, getPublicSchedule } from "@/lib/services/schedule-service";

/** 거주자: 문자 링크로 받은 방문 가능 일정 보기 (이름 일부 가림) */
export async function GET(_req: NextRequest, ctx: RouteContext<"/api/schedule/[token]">) {
  try {
    const { token } = await ctx.params;
    return Response.json(await getPublicSchedule(token));
  } catch (err) {
    return errorResponse(err);
  }
}

/** 거주자: { action: "choose", index, photos? } 일정 선택 → 확정 / { action: "decline", photos? } 가능한 날짜 없음 / { action: "photos", photos } 사진 추가 */
export async function POST(request: NextRequest, ctx: RouteContext<"/api/schedule/[token]">) {
  try {
    const { token } = await ctx.params;
    const body = await readJson<{ action: "choose" | "decline" | "photos"; index?: number; photos?: string[] }>(request);
    if (body.action === "choose") return Response.json(await chooseSlot(token, body.index, body.photos));
    if (body.action === "decline") return Response.json(await declineSlots(token, body.photos));
    if (body.action === "photos") return Response.json(await attachSchedulePhotos(token, body.photos));
    throw new ServiceError("올바르지 않은 요청입니다.");
  } catch (err) {
    return errorResponse(err);
  }
}
