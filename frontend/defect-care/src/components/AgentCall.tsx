"use client";

import {
  Ban,
  Bot,
  CheckCircle2,
  Circle,
  Loader2,
  Mic,
  MicOff,
  Phone,
  PhoneCall,
  PhoneOff,
  Radio,
  Scale,
  SendHorizonal,
  ShieldAlert,
  Sparkles,
  User,
  Volume2,
  VolumeX,
} from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import {
  ACCEPTABLE_VERDICTS,
  AWAITING_HINT,
  DIALOGUE_VERDICT_LABEL,
  VERDICT_LABEL,
  type CallView,
  type PolicyVerdict,
} from "@/lib/agent/types";
import { api } from "@/lib/client-api";
import { DEFECT_LABEL, URGENCY_LABEL } from "@/lib/constants";
import { cn } from "@/lib/utils";
import { ErrorBox, SectionTitle, UrgencyCriteriaHint } from "./ui";

const VERDICT_STYLE: Record<PolicyVerdict, string> = {
  SH_REPAIR: "border-emerald-200 bg-emerald-50 text-emerald-900",
  MGMT_FEE: "border-blue-200 bg-blue-50 text-blue-900",
  SITE_CHECK: "border-amber-200 bg-amber-50 text-amber-900",
  TENANT_PAY: "border-red-200 bg-red-50 text-red-900",
  NOT_ALLOWED: "border-red-200 bg-red-50 text-red-900",
};

function engineLabel(v: CallView): string {
  if (v.engine === "dialogue")
    return `HomeCareOn 대화 엔진 · 수선유지 RAG · ${v.llm === "gemini" ? "Gemini 자연어 대화" : "규칙 모드"}`;
  if (v.engine === "claude") return "Claude API 상담원";
  return "테스트용 상담원";
}

/** SH 동 번호 규칙: 3자리 동의 첫 자리가 단지 (102동 → '1단지 2동') */
function danjiLabel(building: string): string {
  const n = Number(building);
  return n >= 100 && n <= 999 ? `${Math.floor(n / 100)}단지 ${n % 100}동` : "";
}

const SESSION_KEY = "agent-session-id";
function loadSessionId(): string | null {
  try {
    return sessionStorage.getItem(SESSION_KEY);
  } catch {
    return null;
  }
}
function saveSessionId(id: string | null) {
  try {
    if (id) sessionStorage.setItem(SESSION_KEY, id);
    else sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // 저장소를 쓸 수 없는 환경이면 새로고침 시 새 대화로 시작
  }
}

/** TTS 낭독용 텍스트 정제 (마크다운, 특수기호, 영문 티켓번호를 자연스러운 한국어 구어로 변환) */
const TTS_DIGIT: Record<string, string> = {
  "0": "공", "1": "일", "2": "이", "3": "삼", "4": "사",
  "5": "오", "6": "육", "7": "칠", "8": "팔", "9": "구",
};

function cleanTextForSpeech(text: string): string {
  return text
    .replace(/\([^)]*\)/g, "") // 괄호 부가 설명 제거
    .replace(/\*\*(.*?)\*\*/g, "$1") // bold 제거
    .replace(/\*(.*?)\*/g, "$1") // italic 제거
    .replace(/TKT-[A-Za-z0-9-]+/gi, "접수 번호") // 티켓 번호 기계적 낭독 방지
    .replace(/https?:\/\/\S+/g, "") // URL 제거
    .replace(/(?<!\d)(01\d)[-\s]?(\d{3,4})[-\s]?(\d{4})(?!\d)/g, (_, a: string, b: string, c: string) =>
      [a, b, c].map((g) => [...g].map((d) => TTS_DIGIT[d] ?? d).join("")).join(" "),
    )
    .replace(/[#\-~_]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** 문장 단위 분할 (첫 문장 즉시 재생 + 뒷문장 백그라운드 선로딩으로 첫 응답 지연 단축) */
function splitSpeechSentences(text: string): string[] {
  const parts = text
    .split(/(?<=[.!?])\s+/)
    .map((p) => p.trim())
    .filter(Boolean);
  if (parts.length <= 1) return parts;
  const merged: string[] = [];
  for (const part of parts) {
    if (merged.length > 0 && merged[merged.length - 1].length < 10) {
      merged[merged.length - 1] = `${merged[merged.length - 1]} ${part}`;
    } else if (part.length < 8 && merged.length > 0) {
      merged[merged.length - 1] = `${merged[merged.length - 1]} ${part}`;
    } else {
      merged.push(part);
    }
  }
  return merged;
}

// STT 녹음: 말한 뒤 이만큼 조용하면 끝난 것으로 보고 자동 전송 / 말이 없으면 취소 / 한 번에 최대 녹음 시간
// 26.12.11 1.1초 → 0.8초: 턴마다 0.3초 단축. 더 짧으면 '백삼동… 천이백사호'처럼 잠깐 쉬는 말이 중간에 끊길 수 있음
const SILENCE_MS = 800;
const NO_SPEECH_MS = 8000;
const MAX_RECORD_MS = 20000;

/**
 * AI 상담원과 음성(STT/TTS) 및 글로 주고받는 민원 접수 화면
 * 음성은 신경망 엔진만 쓴다 (브라우저 내장 '일반' 음성 합성·인식은 쓰지 않음)
 * - TTS: 대화 엔진 서버 /api/tts (edge-tts 한국어 신경망 보이스 ko-KR-SunHiNeural)
 * - STT: 마이크 녹음 → 대화 엔진 서버 /api/stt (faster-whisper 신경망 음성 인식)
 */
export default function AgentCall() {
  const [view, setView] = useState<CallView | null>(null);
  const [input, setInput] = useState("");
  const [aiTurn, setAiTurn] = useState(true);
  const [error, setError] = useState("");

  // 음성 엔진(STT / TTS) 상태
  const [isListening, setIsListening] = useState(false);
  const [ttsEnabled, setTtsEnabled] = useState(true);
  const [ttsVoice, setTtsVoice] = useState<"ko-KR-InJoonNeural" | "ko-KR-SunHiNeural">("ko-KR-InJoonNeural");
  const [isSpeaking, setIsSpeaking] = useState(false);
  const [isTranscribing, setIsTranscribing] = useState(false); // 녹음한 말을 신경망 STT로 글로 바꾸는 중

  // 실제 전화 통화 시연 모드 (Phone Call Mode)
  const [phoneMode, setPhoneMode] = useState(false);
  const [callSeconds, setCallSeconds] = useState(0);

  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  // STT 녹음 상태 (MediaRecorder + 소리 크기로 말 끝 감지)
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const vadTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const submitRef = useRef(true);
  const currentAudioRef = useRef<HTMLAudioElement | null>(null);
  const speakGenRef = useRef(0);
  const lastSpokenIndexRef = useRef<number>(-1);

  const started = useRef(false);
  const phoneModeRef = useRef(false);
  phoneModeRef.current = phoneMode;
  const ended = view?.awaiting === "done";
  const endedRef = useRef(false);
  endedRef.current = ended;

  /** 통화 타이머 */
  useEffect(() => {
    let timer: any = null;
    if (phoneMode && !ended) {
      timer = setInterval(() => {
        setCallSeconds((s) => s + 1);
      }, 1000);
    } else {
      setCallSeconds(0);
    }
    return () => {
      if (timer) clearInterval(timer);
    };
  }, [phoneMode, ended]);

  /** TTS: 한국어 신경망 보이스로만 낭독. 문장 단위 선로딩으로 첫 소리 응답 속도를 높인다 */
  const speak = (text: string, overrideVoice?: "ko-KR-InJoonNeural" | "ko-KR-SunHiNeural") => {
    if (!ttsEnabled) return;
    const gen = ++speakGenRef.current;
    if (currentAudioRef.current) {
      currentAudioRef.current.pause();
      currentAudioRef.current = null;
    }
    const cleaned = cleanTextForSpeech(text);
    if (!cleaned) return;

    const afterSpeech = () => {
      if (speakGenRef.current !== gen) return;
      setIsSpeaking(false);
      currentAudioRef.current = null;
      // 전화 통화 모드: AI 안내가 끝나면 바로 거주자 마이크를 연다 (진짜 전화처럼)
      if (phoneModeRef.current && !endedRef.current) setTimeout(() => void startListening(), 300);
    };

    const voice = overrideVoice ?? ttsVoice;
    const chunks = splitSpeechSentences(cleaned);
    const ttsUrl = (chunk: string) =>
      `/api/tts?text=${encodeURIComponent(chunk)}&voice=${encodeURIComponent(voice)}&rate=${encodeURIComponent("+12%")}`;

    const audios = chunks.map((chunk, idx) => {
      const a = new Audio(ttsUrl(chunk));
      a.preload = idx <= 1 ? "auto" : "metadata";
      return a;
    });

    const playAt = (idx: number) => {
      if (speakGenRef.current !== gen) return;
      const audio = audios[idx];
      if (!audio) {
        afterSpeech();
        return;
      }
      // 현재 문장이 재생되는 동안 다음 다음 문장까지 미리 버퍼링
      if (audios[idx + 1]) audios[idx + 1].preload = "auto";
      currentAudioRef.current = audio;
      setIsSpeaking(true);
      audio.onended = () => {
        if (speakGenRef.current !== gen) return;
        if (idx + 1 < audios.length) {
          playAt(idx + 1);
        } else {
          afterSpeech();
        }
      };
      audio.onerror = () => {
        if (speakGenRef.current !== gen) return;
        setError("신경망 음성 안내를 불러오지 못했습니다. 화면의 글로 확인해 주세요.");
        afterSpeech();
      };
      audio.play().catch(() => {
        if (speakGenRef.current !== gen) return;
        // 브라우저가 소리 자동 재생을 막은 경우 (화면을 아직 한 번도 누르지 않았을 때 등)
        setIsSpeaking(false);
        currentAudioRef.current = null;
        setError("브라우저가 소리 자동 재생을 막았습니다. 화면을 한 번 누른 뒤 다시 시도해 주세요.");
      });
    };

    playAt(0);
  };

  /** AI 상담원의 새 답변이 오면 자동으로 TTS 낭독 */
  useEffect(() => {
    if (!view || !view.messages || view.messages.length === 0) return;
    const lastIdx = view.messages.length - 1;
    const lastMsg = view.messages[lastIdx];

    if (lastMsg.role === "agent" && lastIdx > lastSpokenIndexRef.current) {
      lastSpokenIndexRef.current = lastIdx;
      speak(lastMsg.text);
    }
  }, [view?.messages, ttsEnabled]);

  /** 새 대화 시작 */
  const connect = () =>
    api<CallView>("/api/agent", { method: "POST", json: {} })
      .then((v) => {
        saveSessionId(v.sessionId);
        setView(v);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setAiTurn(false));

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const saved = loadSessionId();
    if (!saved) {
      connect();
      return;
    }
    api<CallView>("/api/agent", { method: "POST", json: { sessionId: saved } })
      .then((v) => {
        setView(v);
        setAiTurn(false);
      })
      .catch(() => connect());
  }, []);

  const stopAllAudio = () => {
    speakGenRef.current += 1;
    if (currentAudioRef.current) {
      currentAudioRef.current.pause();
      currentAudioRef.current = null;
    }
    stopRecording(false);
    setIsSpeaking(false);
  };

  const restart = () => {
    stopAllAudio();
    lastSpokenIndexRef.current = -1;
    saveSessionId(null);
    setView(null);
    setError("");
    setInput("");
    setAiTurn(true);
    setCallSeconds(0);
    connect();
  };

  const myTurn = !!view && !aiTurn && !ended;

  // 새 메시지가 오면 아래로 스크롤
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: "smooth" });
    if (myTurn && !isListening) inputRef.current?.focus();
  }, [view?.messages.length, aiTurn, myTurn, isListening]);

  /** 메시지 전송 로직 */
  const sendMessage = async (rawText: string) => {
    const text = rawText.trim();
    if (!text || !myTurn || !view) return;

    stopAllAudio();

    setInput("");
    setError("");
    setAiTurn(true);
    setView({ ...view, messages: [...view.messages, { role: "caller", text, at: new Date().toISOString() }] });

    try {
      const nextView = await api<CallView>("/api/agent", {
        method: "POST",
        json: { sessionId: view.sessionId, message: text },
      });
      setView(nextView);
    } catch (err) {
      setError((err as Error).message);
      setView(view);
      setInput(text);
    } finally {
      setAiTurn(false);
    }
  };

  const send = (e: React.FormEvent) => {
    e.preventDefault();
    sendMessage(input);
  };

  /** 녹음에 쓴 마이크·소리 분석기 정리 */
  const cleanupRecording = () => {
    if (vadTimerRef.current) {
      clearInterval(vadTimerRef.current);
      vadTimerRef.current = null;
    }
    audioCtxRef.current?.close().catch(() => {});
    audioCtxRef.current = null;
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
  };

  /** 녹음 끝내기. submit=true 면 녹음한 말을 신경망 STT로 보내 인식 후 전송 */
  const stopRecording = (submit: boolean) => {
    submitRef.current = submit;
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") rec.stop(); // 나머지는 rec.onstop 에서 처리
    else cleanupRecording();
    setIsListening(false);
  };

  /** 녹음 파일 → 대화 엔진 /api/stt (faster-whisper) → 글 → 상담원에게 전송 */
  const transcribe = async (blob: Blob) => {
    setIsTranscribing(true);
    try {
      const ext = blob.type.includes("ogg") ? "ogg" : blob.type.includes("mp4") ? "m4a" : "webm";
      const fd = new FormData();
      fd.append("file", blob, `speech.${ext}`);
      const res = await fetch("/api/stt", { method: "POST", body: fd });
      if (!res.ok) throw new Error((await res.text().catch(() => "")) || `오류 ${res.status}`);
      const text = ((await res.json()) as { text?: string }).text?.trim() ?? "";
      if (text) await sendMessage(text);
      else setError("말씀을 알아듣지 못했어요. 마이크를 눌러 다시 말씀해 주세요.");
    } catch (e) {
      setError(`음성 인식에 실패했습니다: ${(e as Error).message}`);
    } finally {
      setIsTranscribing(false);
    }
  };

  /** STT 마이크 시작: 녹음하면서 소리 크기로 말 시작·끝을 감지해, 말이 끝나면 자동으로 인식·전송 */
  const startListening = async () => {
    if (typeof window === "undefined" || recorderRef.current) return;
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      setError("이 브라우저는 마이크 녹음을 지원하지 않습니다. Chrome 또는 Edge를 이용해 주세요.");
      return;
    }
    // AI 안내 중이면 멈추고 듣기
    if (currentAudioRef.current) {
      currentAudioRef.current.pause();
      currentAudioRef.current = null;
    }
    setIsSpeaking(false);
    setError("");

    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch {
      setError("마이크를 쓸 수 없습니다. 브라우저 주소창 옆에서 마이크 권한을 허용해 주세요.");
      return;
    }
    streamRef.current = stream;

    const mimeType = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"].find((t) =>
      MediaRecorder.isTypeSupported(t),
    );
    const rec = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
    const chunks: Blob[] = [];
    let heard = false; // 실제로 말소리가 들렸는지
    rec.ondataavailable = (e) => {
      if (e.data.size) chunks.push(e.data);
    };
    rec.onstop = () => {
      cleanupRecording();
      recorderRef.current = null;
      if (!submitRef.current) return;
      if (heard && chunks.length) void transcribe(new Blob(chunks, { type: rec.mimeType || "audio/webm" }));
      else setError("말씀이 들리지 않았어요. 마이크를 눌러 다시 말씀해 주세요.");
    };
    recorderRef.current = rec;
    submitRef.current = true;
    rec.start(250);
    setIsListening(true);

    // 말 끝 감지: 처음 0.3초로 주변 소음 크기를 재고, 그보다 큰 소리가 나다가 조용해지면 끝난 것으로 본다
    const ctx = new AudioContext();
    audioCtxRef.current = ctx;
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 2048;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Float32Array(analyser.fftSize);
    const t0 = performance.now();
    let noiseSum = 0;
    let noiseN = 0;
    let lastVoice = t0;
    vadTimerRef.current = setInterval(() => {
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (const v of buf) sum += v * v;
      const rms = Math.sqrt(sum / buf.length);
      const now = performance.now();
      if (now - t0 < 300) {
        noiseSum += rms;
        noiseN += 1;
        return;
      }
      const threshold = Math.max(0.015, (noiseSum / Math.max(noiseN, 1)) * 3);
      if (rms > threshold) {
        heard = true;
        lastVoice = now;
      }
      if ((heard && now - lastVoice > SILENCE_MS) || (!heard && now - t0 > NO_SPEECH_MS) || now - t0 > MAX_RECORD_MS) {
        stopRecording(true);
      }
    }, 100);
  };

  /** 마이크 버튼: 듣는 중이면 지금까지 말한 내용으로 바로 인식·전송, 아니면 듣기 시작 */
  const toggleListening = () => {
    if (isListening) stopRecording(true);
    else void startListening();
  };

  // 화면을 떠날 때 마이크·소리 정리
  useEffect(
    () => () => {
      submitRef.current = false;
      if (recorderRef.current && recorderRef.current.state !== "inactive") recorderRef.current.stop();
      cleanupRecording();
      currentAudioRef.current?.pause();
    },
    [],
  );

  const toggleTts = () => {
    if (ttsEnabled) {
      stopAllAudio();
      setTtsEnabled(false);
    } else {
      setTtsEnabled(true);
    }
  };

  const d = view?.decision;
  const dialogue = view?.engine === "dialogue";
  const hint = !view
    ? null
    : dialogue && view.awaiting === "dongho"
      ? { label: "동·호수와 계약자 성함을 말씀해 주세요", placeholder: "예: 103동 1204호 권승민입니다" }
      : AWAITING_HINT[view.awaiting];

  const f = view?.form;
  const fields: [string, string][] = f
    ? [
        ["이름", f.complainantName],
        ["연락처", f.phone],
        ["단지", [f.apartmentName, danjiLabel(f.building)].filter(Boolean).join(" · ")],
        ["동·호수", f.building && f.unit ? `${f.building}동 ${f.unit}호` : f.building ? `${f.building}동` : ""],
        ["하자 유형", f.defectType ? DEFECT_LABEL[f.defectType] : ""],
        ["긴급도", f.urgency ? URGENCY_LABEL[f.urgency] : ""],
        ["하자 내용", f.description],
      ]
    : [];

  const formatTimer = (sec: number) => {
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  };

  return (
    <div className="relative">
      {/* ─────────────────────────────────────────────────────────────
          📱 실제 통화 모드 시연 풀스크린 오버레이 (Phone Call Mode)
         ───────────────────────────────────────────────────────────── */}
      {phoneMode && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 backdrop-blur-md p-4">
          <div className="relative flex flex-col justify-between w-full max-w-sm h-[640px] rounded-[2.5rem] bg-gradient-to-b from-slate-900 via-slate-800 to-slate-950 text-white p-6 shadow-2xl border-4 border-slate-700/60 overflow-hidden">
            {/* 상단 스피커 & 노치 */}
            <div className="flex flex-col items-center gap-1.5">
              <div className="w-16 h-1 rounded-full bg-slate-700 mb-2" />
              <div className="flex items-center gap-1.5 px-3 py-1 rounded-full bg-white/10 text-[11px] font-medium text-emerald-400 border border-emerald-500/20">
                <span className="size-2 rounded-full bg-emerald-400 animate-ping" />
                HD Voice · 100% 무료 신경망 AI 통화
              </div>
              <h3 className="text-xl font-bold tracking-tight text-white mt-1">SH AI 고객만족센터</h3>
              <p className="text-xs text-slate-400">1600-1004 (24시간 AI 하자접수)</p>
              <p className="text-sm font-semibold tracking-wider text-emerald-400 mt-1">
                {ended ? "통화 종료됨" : `통화 중 · ${formatTimer(callSeconds)}`}
              </p>
            </div>

            {/* 중앙 상담원 상태 및 자막 프리뷰 */}
            <div className="my-auto flex flex-col items-center text-center px-2">
              <div
                className={cn(
                  "relative flex size-28 items-center justify-center rounded-full transition-all duration-300 shadow-xl",
                  isSpeaking
                    ? "bg-emerald-500 text-white ring-8 ring-emerald-500/30 scale-105 animate-pulse"
                    : isListening
                      ? "bg-red-500 text-white ring-8 ring-red-500/30 scale-105"
                      : "bg-blue-600/90 text-white ring-4 ring-blue-500/20",
                )}
              >
                {isSpeaking ? (
                  <Radio className="size-12 animate-pulse" />
                ) : isListening ? (
                  <Mic className="size-12 animate-bounce" />
                ) : (
                  <Bot className="size-12" />
                )}
                {isSpeaking && (
                  <span className="absolute -bottom-2 px-2.5 py-0.5 rounded-full bg-emerald-600 text-[10px] font-bold tracking-wide uppercase shadow">
                    AI 안내 중
                  </span>
                )}
                {isListening && (
                  <span className="absolute -bottom-2 px-2.5 py-0.5 rounded-full bg-red-600 text-[10px] font-bold tracking-wide uppercase shadow animate-pulse">
                    말씀하세요
                  </span>
                )}
              </div>

              {/* 실시간 말풍선 프리뷰 */}
              <div className="mt-6 w-full min-h-[90px] max-h-[140px] overflow-y-auto rounded-2xl bg-white/10 p-3.5 backdrop-blur-sm border border-white/10 text-left">
                {view?.messages && view.messages.length > 0 ? (
                  (() => {
                    const last = view.messages[view.messages.length - 1];
                    return (
                      <div className="space-y-1">
                        <span className="text-[10px] font-semibold text-emerald-400">
                          {last.role === "agent" ? "🤖 AI 상담원" : "👤 나(민원인)"}
                        </span>
                        <p className="text-xs leading-relaxed text-slate-100 whitespace-pre-wrap">{last.text}</p>
                      </div>
                    );
                  })()
                ) : (
                  <p className="text-xs text-slate-400 text-center py-4">연결 중...</p>
                )}
                {isTranscribing && (
                  <p className="text-xs text-amber-300 font-medium italic mt-2">신경망 음성 인식 중…</p>
                )}
                {error && <p className="mt-2 text-[11px] leading-relaxed text-amber-300">{error}</p>}
              </div>
            </div>

            {/* 하단 통화 조작 키패드 및 통화 종료 */}
            <div className="flex flex-col gap-4">
              <div className="grid grid-cols-3 gap-3 text-center">
                {/* 마이크 음소거 / 말하기 */}
                <button
                  type="button"
                  onClick={toggleListening}
                  disabled={ended || aiTurn || isTranscribing}
                  className={cn(
                    "flex flex-col items-center justify-center gap-1 py-3 rounded-2xl transition-all border",
                    isListening
                      ? "bg-red-500/20 text-red-300 border-red-500/40"
                      : "bg-white/5 text-slate-300 border-white/10 hover:bg-white/10 disabled:opacity-40",
                  )}
                >
                  {isListening ? <MicOff className="size-6 text-red-400" /> : <Mic className="size-6" />}
                  <span className="text-[11px]">{isListening ? "음소거" : "내 마이크"}</span>
                </button>

                {/* 음성 엔진 표시 (신경망 보이스 고정, 일반 보이스 전환 없음) */}
                <div className="flex flex-col items-center justify-center gap-1 py-3 rounded-2xl bg-white/5 text-slate-300 border border-white/10">
                  <Sparkles className="size-6 text-amber-400" />
                  <span className="text-[11px]">신경망 보이스</span>
                </div>

                {/* 스피커폰 / 소리 켜기 */}
                <button
                  type="button"
                  onClick={toggleTts}
                  className={cn(
                    "flex flex-col items-center justify-center gap-1 py-3 rounded-2xl transition-all border",
                    ttsEnabled
                      ? "bg-blue-500/20 text-blue-300 border-blue-500/40"
                      : "bg-white/5 text-slate-400 border-white/10",
                  )}
                >
                  {ttsEnabled ? <Volume2 className="size-6 text-blue-400" /> : <VolumeX className="size-6" />}
                  <span className="text-[11px]">{ttsEnabled ? "스피커폰" : "음소거"}</span>
                </button>
              </div>

              {/* 통화 종료 버튼 */}
              <div className="flex items-center justify-center gap-6 pt-2">
                <button
                  type="button"
                  onClick={() => {
                    stopAllAudio();
                    setPhoneMode(false);
                  }}
                  className="flex items-center justify-center size-16 rounded-full bg-red-600 hover:bg-red-700 text-white shadow-lg shadow-red-600/40 transition-transform active:scale-95"
                  title="통화 종료"
                >
                  <PhoneOff className="size-8" />
                </button>
              </div>

              <p className="text-center text-[10px] text-slate-400">
                빨간 버튼을 누르면 통화가 종료되고 접수 내역 화면으로 돌아갑니다.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* ─────────────────────────────────────────────────────────────
          웹 화면 (통화 + 수선유지 RAG 판정 및 실시간 접수 양식)
         ───────────────────────────────────────────────────────────── */}
      <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_22rem]">
        {/* 대화 영역 */}
        <section className="card flex h-[min(44rem,calc(100dvh-11rem))] min-h-[30rem] flex-col overflow-hidden">
          {/* 상단 헤더 바 */}
          <div className="flex items-center gap-3 border-b border-slate-100 px-4 py-3">
            <span
              className={cn(
                "flex size-9 items-center justify-center rounded-full transition-colors",
                isSpeaking ? "bg-emerald-100 text-emerald-700 animate-pulse" : "bg-blue-100 text-blue-700",
              )}
            >
              <Bot className="size-4" />
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <p className="text-sm font-semibold text-slate-900">AI 시설물 접수센터 (음성 통화)</p>
                {isSpeaking && (
                  <span className="flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[10px] font-medium text-emerald-700 border border-emerald-200">
                    <span className="size-1.5 rounded-full bg-emerald-600 animate-ping" /> 신경망 음성 낭독 중
                  </span>
                )}
              </div>
              <p className="truncate text-[11px] text-slate-500">
                {view ? engineLabel(view) : "연결 중…"} · 한국어 Neural 음성(0원) 연동
              </p>
            </div>

            {/* 실제 스마트폰 통화 시연 모드 버튼 */}
            <button
              type="button"
              onClick={() => {
                setPhoneMode(true);
                // 통화 시작 시 아직 안 읽었으면 낭독
                if (view?.messages && view.messages.length > 0) {
                  const last = view.messages[view.messages.length - 1];
                  if (last.role === "agent" && !isSpeaking) {
                    speak(last.text);
                  }
                }
              }}
              className="btn-primary px-3 py-1.5 text-xs flex items-center gap-1.5 bg-emerald-600 hover:bg-emerald-700 text-white shadow-sm"
              title="스마트폰 실제 통화 화면으로 시연하기"
            >
              <PhoneCall className="size-3.5" />
              <span>실제 통화 시연 모드</span>
            </button>

            {/* 보이스 선택 (남성 InJoon / 여성 SunHi, +10% 대화 속도) */}
            <select
              value={ttsVoice}
              onChange={(e) => {
                const nextVoice = e.target.value as "ko-KR-InJoonNeural" | "ko-KR-SunHiNeural";
                setTtsVoice(nextVoice);
                const lastAgentMsg = [...(view?.messages ?? [])].reverse().find((m) => m.role === "agent");
                speak(
                  lastAgentMsg?.text || "안녕하세요, SH 시설물 접수센터입니다. 무엇을 도와드릴까요?",
                  nextVoice,
                );
              }}
              className="rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700"
              title="상담원 목소리 선택 (선택 시 바로 미리듣기)"
            >
              <option value="ko-KR-InJoonNeural">남성 (InJoon)</option>
              <option value="ko-KR-SunHiNeural">여성 (SunHi)</option>
            </select>

            {/* 음성 안내 켜기/끄기 토글 버튼 */}
            <button
              type="button"
              onClick={toggleTts}
              className={cn(
                "btn-secondary px-2.5 py-1.5 text-xs flex items-center gap-1",
                ttsEnabled ? "text-blue-700 bg-blue-50/80" : "text-slate-400",
              )}
              title={ttsEnabled ? "음성 안내 끄기" : "음성 안내 켜기"}
            >
              {ttsEnabled ? <Volume2 className="size-3.5" /> : <VolumeX className="size-3.5" />}
              <span className="hidden sm:inline">{ttsEnabled ? "음성 켜짐" : "음소거"}</span>
            </button>

            <button onClick={restart} disabled={aiTurn && !ended} className="btn-secondary px-2.5 py-1.5 text-xs">
              새 대화
            </button>
          </div>

          {/* 메시지 대화창 */}
          <div ref={scrollRef} className="flex-1 space-y-4 overflow-y-auto bg-slate-50/60 px-4 py-4">
            {view?.messages.map((m, i) => {
              const ai = m.role === "agent";
              return (
                <div key={i} className={cn("flex items-end gap-2", ai ? "justify-start" : "flex-row-reverse")}>
                  <span
                    className={cn(
                      "flex size-7 shrink-0 items-center justify-center rounded-full",
                      ai ? "bg-blue-100 text-blue-700" : "bg-slate-200 text-slate-600",
                    )}
                  >
                    {ai ? <Bot className="size-3.5" /> : <User className="size-3.5" />}
                  </span>
                  <div className={cn("max-w-[80%] space-y-0.5", !ai && "text-right")}>
                    <p className="px-1 text-[11px] text-slate-400">{ai ? "AI 상담원 (음성 안내)" : "민원인(나)"}</p>
                    <p
                      className={cn(
                        "inline-block rounded-2xl px-3.5 py-2 text-left text-sm leading-relaxed whitespace-pre-wrap",
                        ai
                          ? "rounded-bl-sm border border-slate-200 bg-white text-slate-800"
                          : "rounded-br-sm bg-blue-600 text-white",
                      )}
                    >
                      {m.text}
                    </p>
                  </div>
                </div>
              );
            })}
            {aiTurn && (
              <div className="flex items-center gap-2 pl-9 text-xs text-slate-400">
                <Loader2 className="size-3.5 animate-spin" /> {view ? "AI 상담원이 답변을 생각하고 있어요…" : "상담원 연결 중…"}
              </div>
            )}
            {ended && (
              <p className="py-2 text-center text-xs text-slate-400">— 대화가 끝났습니다. 새로 접수하려면 ‘새 대화’를 누르세요 —</p>
            )}
          </div>

          {view?.notice && <div className="border-t border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-800">{view.notice}</div>}
          {error && <div className="px-4 pt-3"><ErrorBox message={error} /></div>}

          {/* 하단 음성 마이크 및 텍스트 입력 바 */}
          {!ended && (
            <form onSubmit={send} className="space-y-1.5 border-t border-slate-100 p-3 bg-white">
              <p
                className={cn(
                  "flex items-center gap-1.5 px-1 text-xs font-medium",
                  isListening ? "text-red-600" : myTurn ? "text-blue-700" : "text-slate-400",
                )}
              >
                <span
                  className={cn(
                    "size-2 rounded-full",
                    isListening ? "bg-red-500 animate-ping" : myTurn ? "animate-pulse bg-blue-600" : "bg-slate-300",
                  )}
                />
                {isListening
                  ? "🎙️ 말씀해 주세요, 듣고 있습니다... (말이 끝나면 자동 인식·전송)"
                  : isTranscribing
                    ? "신경망 음성 인식으로 말씀을 글로 바꾸는 중…"
                    : myTurn
                    ? `내 차례 — ${hint?.label || "말씀하시거나 입력하세요"}`
                    : "AI 차례 — 답변을 기다려 주세요"}
              </p>
              <div className="flex gap-2 items-center">
                {/* STT 마이크 버튼 */}
                <button
                  type="button"
                  onClick={toggleListening}
                  disabled={!myTurn || isTranscribing}
                  className={cn(
                    "flex size-10 shrink-0 items-center justify-center rounded-xl transition-all border",
                    isListening
                      ? "bg-red-600 text-white border-red-700 shadow-md shadow-red-200 animate-pulse"
                      : "bg-slate-100 text-slate-700 border-slate-200 hover:bg-blue-50 hover:text-blue-600 hover:border-blue-300 disabled:opacity-40 disabled:hover:bg-slate-100 disabled:hover:text-slate-700",
                  )}
                  title={isListening ? "말하기 끝 (바로 인식)" : "마이크로 말하기"}
                  aria-label={isListening ? "말하기 끝 (바로 인식)" : "마이크로 말하기"}
                >
                  {isListening ? <MicOff className="size-4 animate-bounce" /> : <Mic className="size-4" />}
                </button>

                {/* 텍스트 입력창 */}
                <input
                  ref={inputRef}
                  className={cn("input flex-1", isListening && "border-red-400 bg-red-50/30 placeholder:text-red-500")}
                  placeholder={
                    isListening
                      ? "듣고 있습니다... 말씀해 주세요"
                      : isTranscribing
                        ? "음성 인식 중…"
                        : myTurn
                        ? hint?.placeholder || "마이크 버튼을 누르거나 글을 입력하세요"
                        : "AI가 안내하는 중입니다"
                  }
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  disabled={!myTurn}
                  maxLength={1000}
                />

                {/* 전송 버튼 */}
                <button
                  type="submit"
                  className="btn-primary shrink-0 px-3.5 h-10 rounded-xl"
                  disabled={!myTurn || !input.trim()}
                  aria-label="보내기"
                >
                  <SendHorizonal className="size-4" />
                </button>
              </div>
            </form>
          )}
        </section>

        {/* 오른쪽: 판정 + 접수 양식 */}
        <div className="space-y-5">
          <section className="card">
            <SectionTitle title="비용부담 판정" action={<Scale className="size-4 text-slate-400" />} />
            <div className="p-4">
              {!d ? (
                <p className="text-xs leading-relaxed text-slate-500">
                  {dialogue
                    ? "고장 내용과 경위를 들으면 수선유지 RAG가 「시설물 수선비 비용부담 기준」 일람표에서 항목을 찾고, 원인·입주일로 비용 부담을 판정합니다. 거주자 부담이어도 안내 후 원하시면 접수합니다."
                    : "하자 내용을 들으면 「시설물 수선비 비용부담 기준」과 「주택관리규정 시행내규」에 따라 판정합니다. 입주자 부담이거나 허용되지 않는 요청은 접수하지 않습니다."}
                </p>
              ) : (
                <div className={cn("space-y-2 rounded-lg border p-3 text-sm", VERDICT_STYLE[d.verdict])}>
                  <p className="flex items-center gap-1.5 font-semibold">
                    {d.verdict === "SH_REPAIR" || d.verdict === "MGMT_FEE" || (!dialogue && ACCEPTABLE_VERDICTS.includes(d.verdict)) ? (
                      <CheckCircle2 className="size-4" />
                    ) : d.verdict === "NOT_ALLOWED" ? (
                      <Ban className="size-4" />
                    ) : (
                      <ShieldAlert className="size-4" />
                    )}
                    {(dialogue ? DIALOGUE_VERDICT_LABEL : VERDICT_LABEL)[d.verdict]}
                  </p>
                  <p className="text-xs">
                    <b>항목</b> · {d.item}
                  </p>
                  {dialogue && d.explanation && (
                    <p className="text-xs leading-relaxed">
                      <b>안내</b> · {d.explanation}
                    </p>
                  )}
                  <p className="text-xs leading-relaxed">
                    <b>근거</b> · {d.basis}
                  </p>
                </div>
              )}
            </div>
          </section>

          <section className="card">
            <SectionTitle title="접수 양식" />
            <dl className="divide-y divide-slate-100">
              {fields.map(([label, value]) => (
                <div key={label} className="flex items-start gap-2 px-4 py-2 text-sm">
                  {value ? (
                    <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-emerald-600" />
                  ) : (
                    <Circle className="mt-0.5 size-4 shrink-0 text-slate-300" />
                  )}
                  <dt className="flex w-16 shrink-0 items-center gap-1 text-xs text-slate-500">
                    {label}
                    {label === "긴급도" && <UrgencyCriteriaHint align="right" />}
                  </dt>
                  <dd className={cn("min-w-0 flex-1 break-words", value ? "text-slate-900" : "text-slate-400")}>{value || "—"}</dd>
                </div>
              ))}
            </dl>
            {view?.submitted && (
              <div className="m-4 mt-1 space-y-1 rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-900">
                <p className="font-semibold">접수 완료 · {view.submitted.receiptNo}</p>
                <p className="text-xs">
                  {view.submitted.contractorName
                    ? `배정 업체: ${view.submitted.contractorName}`
                    : "관리자 확인 대기 (업체 배정 예정)"}
                </p>
                {dialogue && <p className="text-xs">관리자가 민원 상세에서 업체와 방문 일정을 조율한 뒤 거주자에게 일정 선택 문자를 보냅니다.</p>}
                {view.submitted.complaintId ? (
                  <Link href={`/complaints/${view.submitted.complaintId}`} className="inline-block text-xs font-medium text-blue-700 hover:underline">
                    민원 상세 보기 →
                  </Link>
                ) : (
                  <p className="text-xs text-amber-800">관리자 웹에 등록되지 않은 임시 접수번호입니다.</p>
                )}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
