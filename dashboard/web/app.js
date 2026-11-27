"use strict";

const $ = id => document.getElementById(id);
const clientId = crypto.randomUUID();
const inProgress = new Set(["REQUESTED", "MODE_PENDING", "TRACK_ALIGN", "ALIGNMENT_READY"]);
const names = {
  READY: "준비 완료", CONNECTING: "연결 중", UNAVAILABLE: "연결할 수 없음",
  STALE: "프레임 지연", LOADING: "모델 로딩 중", FAULT: "이상 감지",
  STANDBY: "대기", REQUESTED: "요청 접수", MODE_PENDING: "모의 모드 확인 중",
  TRACK_ALIGN: "정렬 관측 중", ALIGNMENT_READY: "정렬 조건 충족",
  WAITING_FOR_REQUEST: "새 요청 대기", CHECKING: "준비 조건 확인 중",
  WAITING_FOR_SIMULATED_MODE: "모의 FC 모드 응답 대기",
  SIMULATED_MODE_CONFIRMED: "모의 FC 모드 확인",
  MODE_REJECTED: "모의 FC 모드가 요청을 거절했습니다",
  DETECTION_OFF: "탐지 꺼짐", PILOT_OVERRIDE: "조종자 우선 전환",
  TARGET_STALE: "대상 관측 유실", RANGE_INVALID: "거리 센서 데이터 무효",
  FC_LINK_LOST: "모의 FC 링크 끊김", VIO_NOT_READY: "위치 추정 무효",
  SESSION_EXPIRED: "조작 세션 만료", SESSION_STALE: "서버 세션이 변경됐습니다",
  OPERATOR_OFF: "사용자가 해제했습니다", NO_OBSERVATION: "대상 대기",
  COLLECTING: "정렬 표본 수집 중", ALIGNED: "정렬 조건 충족",
  DISTANCE_OUTSIDE_TOLERANCE: "거리 허용 오차 초과",
  CONFIG_VERSION_MISMATCH: "다른 화면에서 설정이 변경됐습니다. 최신 값을 불러왔습니다",
  CONFIG_EXIT_MUST_EXCEED_ENTER: "해제 범위는 진입 범위보다 커야 합니다",
  CONFIG_PIXEL_RANGE: "픽셀 입력값이 범위를 벗어났습니다",
  CONFIG_DURATION_RANGE: "유지 시간은 0.1~3초여야 합니다",
  MISSION_ACTIVE: "모의 임무를 해제한 뒤 설정을 변경할 수 있습니다",
  MISSION_ALREADY_REQUESTED: "모의 임무가 이미 요청됐습니다",
  DETECTION_DISABLED: "AI 탐지를 켠 뒤 모의 임무를 시작하세요",
  CONFIG_SAVE_FAILED: "설정을 파일에 저장할 수 없습니다",
  SIMULATION_PROFILE_LOAD_ERROR: "저장된 모의 설정을 읽을 수 없음",
  SIMULATION_PROFILE_WRITE_ERROR: "모의 설정을 저장할 수 없음",
  RUNTIME_STARTED: "대시보드 시작", MODEL_READY: "GPU 모델 준비", INPUT_READY: "영상 입력 준비",
  INPUT_UNAVAILABLE: "영상 입력 없음", MODEL_FAULT: "모델 오류",
  INFERENCE_ERROR: "추론 오류", SIMULATION_STATE: "모의 상태 변경",
  SIMULATION_PROFILE_UPDATED: "모의 설정 적용", SIMULATION_FAULT_SET: "시험 상황 변경",
  DETECTION_ON: "탐지 켬", OPERATOR_REQUEST: "조작 요청", SENSOR_READER_ERROR: "센서 입력 오류"
};
const configFields = {
  enter_x: "enter-x", enter_y: "enter-y", exit_x: "exit-x",
  exit_y: "exit-y", method: "method", hold_sec: "hold"
};
let snapshot;
let profile;
let configEdited = false;
let activeView = "rgb";
let busy = false;
let frameUrl;
let renderedId;
let noticeTimer;
let outage = false;

function label(value) {
  return names[value] ?? value ?? "—";
}

function set(id, value) {
  $(id).textContent = value ?? "—";
}

function badge(id, text, tone) {
  set(id, text);
  $(id).dataset.tone = tone;
}

function notify(message) {
  set("feedback", message);
  $("feedback").hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $("feedback").hidden = true; }, 5500);
}

async function request(path, method = "GET", payload) {
  const options = { method, signal: AbortSignal.timeout(4000) };
  if (payload !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "요청에 실패했습니다");
  return data;
}

function clearFrame(message) {
  $("preview").hidden = true;
  $("preview").removeAttribute("src");
  if (frameUrl) URL.revokeObjectURL(frameUrl);
  frameUrl = undefined;
  renderedId = undefined;
  $("empty").hidden = false;
  set("empty", message);
  set("frame-meta", "—");
  $("objects").replaceChildren();
}

async function drawFrame(runtime) {
  const view = activeView;
  const frame = runtime.previews[view];
  if (!frame) {
    const message = runtime.input_error ||
      (view === "overlay" && !runtime.detection_enabled ? "AI 탐지가 꺼져 있습니다" :
      view === "overlay" && runtime.model_error ? runtime.model_error :
      runtime.input !== "READY" ? "프레임 수신 대기 중" :
      view === "overlay" ? "추론 결과 대기 중" : "이 입력에는 해당 카메라 스트림이 없습니다");
    clearFrame(message);
    return;
  }

  if (renderedId !== frame.id) {
    const response = await fetch(`/api/v1/video/${view}?id=${frame.id}`, {signal: AbortSignal.timeout(3000)});
    if (!response.ok || activeView !== view) return;
    const id = Number(response.headers.get("X-Frame-Id"));
    const blob = await response.blob();
    if (activeView !== view) return;
    if (frameUrl) URL.revokeObjectURL(frameUrl);
    frameUrl = URL.createObjectURL(blob);
    $("preview").src = frameUrl;
    $("preview").hidden = false;
    $("empty").hidden = true;
    renderedId = id;
  }
  const matched = renderedId === frame.id;
  const fields = [`프레임 ${renderedId}`];
  if (matched) {
    fields.push(`${frame.width} × ${frame.height}`, `${frame.clock} ${frame.timestamp_s.toFixed(3)} s`);
    if (runtime.source === "OAK") fields.push(`수신 후 ${frame.age_ms} ms`);
    if (view === "overlay") fields.push(`추론 ${frame.inference_ms} ms`, `마스크 ${frame.mask_count}개`);
    if (view === "depth") fields.push(`유효 픽셀 ${frame.valid_percent}%`, "RGB와 미정렬");
  }
  set("frame-meta", fields.join(" · "));
  const detections = matched ? frame.detections : null;
  $("objects").replaceChildren(...(detections || []).map(item => {
    const element = document.createElement("li");
    element.textContent = `${item.name} ${(item.confidence * 100).toFixed(1)}%`;
    return element;
  }));
  if (view === "overlay" && detections?.length === 0) {
    const element = document.createElement("li");
    element.textContent = "검출된 대상 없음";
    $("objects").append(element);
  }
}

function applyProfile(next) {
  profile = next;
  configEdited = false;
  for (const [key, id] of Object.entries(configFields)) $(id).value = profile[key];
  set("version", `적용 버전 ${profile.version}`);
}

function drawAlignment(alignment) {
  const canvas = $("alignment");
  const drawing = canvas.getContext("2d");
  const x = canvas.width / 2;
  const y = canvas.height / 2;
  drawing.fillStyle = "#101720";
  drawing.fillRect(0, 0, canvas.width, canvas.height);
  drawing.strokeStyle = "#28384a";
  drawing.lineWidth = 1;
  for (let point = 40; point < canvas.width; point += 40) {
    drawing.beginPath();
    drawing.moveTo(point, 0);
    drawing.lineTo(point, canvas.height);
    drawing.stroke();
  }
  for (let point = 40; point < canvas.height; point += 40) {
    drawing.beginPath();
    drawing.moveTo(0, point);
    drawing.lineTo(canvas.width, point);
    drawing.stroke();
  }
  if (profile) {
    drawing.lineWidth = 3;
    drawing.strokeStyle = "#e8bb74";
    drawing.setLineDash([8, 8]);
    drawing.strokeRect(x - profile.exit_x, y - profile.exit_y, profile.exit_x * 2, profile.exit_y * 2);
    drawing.setLineDash([]);
    drawing.strokeStyle = "#75cfe0";
    drawing.strokeRect(x - profile.enter_x, y - profile.enter_y, profile.enter_x * 2, profile.enter_y * 2);
  }
  drawing.strokeStyle = "#f1f5fa";
  drawing.beginPath();
  drawing.moveTo(x - 12, y);
  drawing.lineTo(x + 12, y);
  drawing.moveTo(x, y - 12);
  drawing.lineTo(x, y + 12);
  drawing.stroke();
  const sample = alignment?.sample;
  if (sample) {
    drawing.fillStyle = alignment.ready ? "#91e1b2" : "#ffadac";
    drawing.beginPath();
    drawing.arc(x + sample.x, y + sample.y, 10, 0, Math.PI * 2);
    drawing.fill();
  }
  set("alignment-info", sample ?
    `${label(alignment.reason)} · X ${sample.x} / Y ${sample.y} px · 거리 오차 ${sample.distance_error} m · 표본 ${alignment.sample_count}` :
    "모의 대상 대기 중");
}

function buttons() {
  const {runtime, simulation} = snapshot || {};
  const disabled = !snapshot || outage || busy;
  const simActive = inProgress.has(simulation?.state);
  $("detect-on").disabled = disabled || runtime.detection_enabled;
  $("detect-off").disabled = disabled || !runtime.detection_enabled;
  $("mission-on").disabled = disabled || simActive || !runtime.detection_enabled;
  $("mission-off").disabled = disabled || (!simActive && simulation?.state !== "FAULT");
  $("fault").disabled = disabled;
  $("save").disabled = disabled || simActive || !profile;
  for (const id of Object.values(configFields)) $(id).disabled = disabled || simActive;
}

function render(next) {
  const {runtime, simulation, flight, vio, range, spray} = next;
  const newSession = snapshot?.session_id !== next.session_id;
  if (newSession) {
    profile = undefined;
    configEdited = false;
    clearFrame("프레임 대기 중");
  }
  snapshot = next;
  badge("connection", "Jetson 연결됨", "good");
  set("source", runtime.source === "FILE_REPLAY" ? "파일 재생" : "OAK 카메라");
  set("model", runtime.device ? `${label(runtime.model)} · ${runtime.device}` : label(runtime.model));
  set("flight", flight.connected ?
    [flight.family, flight.mode, flight.version, "읽기 전용"].filter(Boolean).join(" · ") :
    flight.error ? "텔레메트리 오류" : "연결 확인 안 됨");
  set("sensors", `${vio.valid ? "유효" : "미검증"} / ${range.valid ?
    range.meters + " m" : range.error ? "포트 오류" : range.signal != null ? "값 무효 또는 지연" : "미검증"}`);
  $("sensors").title = range.error ?? "";
  $("flight").title = flight.estimator_flags != null ? `FC 추정 상태 플래그 ${flight.estimator_flags}` : (flight.error ?? "");
  badge("input", label(runtime.input), runtime.input === "READY" ? "good" : runtime.input === "CONNECTING" ? "neutral" : "bad");
  const detecting = !!runtime.previews.overlay;
  badge("detection", !runtime.detection_enabled ? "꺼짐" :
    runtime.model_error ? "오류" : detecting ? "추론 완료" : "입력 대기",
    !runtime.detection_enabled ? "neutral" : runtime.model_error ? "bad" : detecting ? "good" : "neutral");
  set("model-error", runtime.model_error);
  $("model-error").hidden = !runtime.model_error;
  set("mission", label(simulation.state));
  set("mode", simulation.mode === "SIMULATED_EXTERNAL" ? "외부 제어 (모의)" : "수동 (모의)");
  set("reason", label(simulation.reason));
  set("spray", spray.permitted ? "허용" : "차단");
  if (!busy) $("fault").value = simulation.fault ?? "";
  const measure = (id, value, unit) => set(id, value == null ? "—" : `${value} ${unit}`);
  measure("capture-fps", runtime.capture_fps, "FPS");
  measure("inference-fps", runtime.inference_fps, "FPS");
  measure("p95", runtime.p95_ms, "ms");
  const sharpness = runtime.previews.rgb?.sharpness;
  set("quality", sharpness == null ? "RGB 선명도 관측 대기" : `RGB 선명도 지표 ${sharpness} (Laplacian 분산)`);
  const camera = runtime.sensors.camera;
  const imu = runtime.sensors.imu;
  if (camera) {
    const parts = Object.values(camera.sensors);
    parts.push(camera.rgb_autofocus ? "AF 지원" : "AF 미감지", `USB ${camera.usb_speed}`);
    parts.push(imu ? `IMU ${camera.imu_model} · 자이로 ${imu.gyro_rad_s.map(x => x.toFixed(3)).join(", ")} rad/s` :
      `IMU ${camera.imu_model ?? "미감지"} · 샘플 없음`);
    set("camera", parts.join(" · "));
  } else {
    set("camera", runtime.source === "FILE_REPLAY" ? runtime.source_name : (runtime.input_error ?? "장치 확인 중"));
  }
  $("events").replaceChildren(...runtime.events.slice(-12).reverse().map(event => {
    const item = document.createElement("li");
    const heading = document.createElement("b");
    heading.textContent = label(event.event);
    item.append(heading, document.createTextNode(event.reason ? label(event.reason) : event.action ?? (
      event.version ? `버전 ${event.version}` : event.startup_ms ? `준비 ${(event.startup_ms / 1000).toFixed(1)}초` : "")));
    return item;
  }));
  drawAlignment(simulation.alignment);
  buttons();
  return newSession;
}

async function poll() {
  try {
    const next = await request("/api/v1/status");
    outage = false;
    const newSession = render(next);
    if (newSession || !profile || (!configEdited && profile.version !== next.simulation.alignment.profile_version)) {
      applyProfile(await request("/api/v1/config/alignment"));
      drawAlignment(next.simulation.alignment);
      buttons();
    }
    if (inProgress.has(next.simulation.state)) {
      await request("/api/v1/simulation/heartbeat", "POST", {client_id: clientId, session_id: next.session_id});
    }
    try {
      await drawFrame(next.runtime);
    } catch {
      clearFrame("영상 프레임을 받을 수 없습니다");
    }
  } catch {
    outage = true;
    badge("connection", "Jetson 연결 끊김", "bad");
    badge("detection", "확인 불가", "neutral");
    badge("input", "연결 끊김", "bad");
    for (const id of ["model", "source", "flight", "sensors", "mission", "mode", "spray",
                      "capture-fps", "inference-fps", "p95", "quality", "camera"]) set(id, "—");
    set("reason", "Jetson 상태를 가져올 수 없습니다");
    set("alignment-info", "—");
    $("events").replaceChildren();
    clearFrame("서버 연결 대기 중");
    buttons();
  } finally {
    setTimeout(poll, 650);
  }
}

async function perform(action) {
  if (!snapshot || outage || busy) return;
  busy = true;
  buttons();
  try {
    await action();
  } catch (error) {
    notify(label(error.message));
  } finally {
    busy = false;
    buttons();
  }
}

function command(action) {
  return perform(async () => {
    const result = await request(`/api/v1/${action}`, "POST", {
      client_id: clientId, session_id: snapshot.session_id, request_id: crypto.randomUUID()
    });
    if (result.status === "PENDING") notify("모의 임무 요청을 접수했습니다");
    if (action === "detection/disable" && activeView === "overlay") clearFrame("AI 탐지가 꺼져 있습니다");
  });
}

for (const [id, action] of Object.entries({
  "detect-on": "detection/enable", "detect-off": "detection/disable",
  "mission-on": "mission/enable", "mission-off": "mission/disable"
})) $(id).addEventListener("click", () => command(action));

for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => {
    activeView = button.dataset.view;
    for (const item of document.querySelectorAll("[data-view]")) {
      item.setAttribute("aria-pressed", String(item === button));
    }
    clearFrame("프레임 대기 중");
    if (snapshot && !outage) drawFrame(snapshot.runtime).catch(() => clearFrame("프레임 대기 중"));
  });
}
$("fault").addEventListener("change", () => perform(() =>
  request("/api/v1/simulation/fault", "POST", {fault: $("fault").value || null, session_id: snapshot.session_id})));
$("profile").addEventListener("input", () => { configEdited = true; });
$("profile").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const body = {version: profile.version, session_id: snapshot.session_id};
    for (const [key, id] of Object.entries(configFields)) body[key] = key === "method" ? $(id).value : Number($(id).value);
    try {
      applyProfile(await request("/api/v1/config/alignment", "PATCH", body));
      drawAlignment(snapshot.simulation.alignment);
      notify("모의 정렬 설정을 적용했습니다");
    } catch (error) {
      if (error.message === "CONFIG_VERSION_MISMATCH") applyProfile(await request("/api/v1/config/alignment"));
      throw error;
    }
  });
});
request("/api/v1/simulation/comparison").then(data => {
  const times = [data.results.strict_example.first_aligned_sec, data.results.relaxed_proposal.first_aligned_sec];
  if (times.every(value => value != null)) {
    set("comparison", `합성 ${data.samples}프레임 · 엄격 예시 ${times[0]}초 · 완화 제안 ${times[1]}초`);
  }
}).catch(() => {});
poll();
