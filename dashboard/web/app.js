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
  MODE_TIMEOUT: "모의 FC 응답 시간 초과", MODE_CHANGED: "운용 모드 변경",
  DRY_RUN_REQUIRED: "Dry Run을 선택하세요", FLIGHT_CONFIG_LOCKED: "무장·비행 또는 FC 상태 불명으로 설정 잠김",
  LIVE_OUTPUT_DISABLED: "Live 출력 비활성", DRY_RUN_OUTPUT_BLOCKED: "Dry Run에서 출력 차단",
  VIDEO_CAPTURE_OUTPUT_BLOCKED: "영상촬영 모드에서 AI 기체제어 차단",
  AIM_OUT_OF_FRAME: "조준점이 유효 영상 범위를 벗어났습니다",
  OFFSET_INVALID: "X/Y 오프셋을 확인하세요", SPACING_INVALID: "인접 간격은 양수여야 합니다",
  CONFIG_STORE_UNAVAILABLE: "저장 경로를 지정해 실행하세요",
  CALIBRATION_NOT_VERIFIED: "보정 실측 미완료", PROFILE_NOT_CONFIRMED: "장착 확인 대기",
  PAYLOAD_FIT_UNVERIFIED: "분사 적합성 미검증", COMMON_VALVE_NO_INDIVIDUAL_CONTROL: "공통 밸브",
  TARGET_SHAPE_UNCERTAIN: "형태 추정 대기",
  HORIZONTAL: "가로형", VERTICAL: "세로형", COMPACT: "정방형에 가까움", UNKNOWN: "미확인",
  CONFIG_SAVE_FAILED: "설정을 파일에 저장할 수 없습니다",
  SIMULATION_PROFILE_LOAD_ERROR: "저장된 모의 설정을 읽을 수 없음",
  SIMULATION_PROFILE_WRITE_ERROR: "모의 설정을 저장할 수 없음",
  RUNTIME_STARTED: "대시보드 시작", MODEL_READY: "추론 모델 준비", INPUT_READY: "영상 입력 준비",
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
let detectionPending = false;
let statusRevision = 0;
let frameRevision = 0;
let frameUrl;
let renderedId;
let noticeTimer;
let outage = false;
let frameGeometry;
let calibrationVersion;
let calibrationEdited = false;
let proposedAim;
let previewPending = false;
let previewSequence = 0;
let previewTimer;
let alignmentConfigVersion;
const viewport = $("preview").parentElement;
const quad = "quad_nozzle_linear";
const tabs = document.querySelector(".tabs");
const viewButtons = [...tabs.querySelectorAll("[data-view]")];
const serverName = $("connection").dataset.environment || "Jetson";
const listKeys = new Map();
let alignmentKey;
let videoAimKey;
const videoColors = {
  current: "#c8e1e6", draft: "#f1b05f", enter: "#c8e1e6", exit: "#e8bb74",
  camera: "#d1d5db", shadow: "#000", ready: "#91e1b2", pending: "#ffadac"
};
const diagramColors = {
  current: "#292929", draft: "#865d25", enter: "#666", exit: "#737373",
  camera: "#737373", shadow: "transparent", ready: "#3e644d", pending: "#9a443d"
};

function label(value) {
  return names[value] ?? value ?? "—";
}

function set(id, value) {
  const node = $(id);
  const text = String(value ?? "—");
  if (node.textContent !== text) node.textContent = text;
}

function badge(id, text, tone) {
  set(id, text);
  const node = $(id);
  if (node.dataset.tone !== tone) node.dataset.tone = tone;
}

function updateList(id, entries, createItem) {
  const key = JSON.stringify(entries);
  if (listKeys.get(id) === key) return;
  $(id).replaceChildren(...(entries.length ? entries.map(createItem) : []));
  listKeys.set(id, key);
}

function updateDetections(detections) {
  $("detection-results").hidden = detections == null;
  if (detections == null) return;
  set("result-count", detections.length ? detections.length + "개" : "검출된 대상 없음");
  const entries = detections.map(item => [item.name, (item.confidence * 100).toFixed(1) + "%"]);
  updateList("objects", entries, ([name, confidence]) => {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    const score = document.createElement("span");
    title.textContent = name;
    score.textContent = confidence;
    item.append(title, score);
    return item;
  });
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
  ++frameRevision;
  if (frameUrl) {
    $("preview").hidden = true;
    $("preview").removeAttribute("src");
    URL.revokeObjectURL(frameUrl);
  }
  frameUrl = undefined;
  renderedId = undefined;
  frameGeometry = undefined;
  $("video-aim").hidden = true;
  $("empty").hidden = false;
  set("empty-message", message);
  set("frame-meta", "—");
  updateDetections(null);
}

async function drawFrame(runtime) {
  const view = activeView;
  const revision = frameRevision;
  const frame = runtime.previews[view];
  if (!frame) {
    const message = view === "overlay" && !runtime.detection_enabled ? "AI 탐지가 꺼져 있습니다" :
      view === "overlay" && runtime.model_error ? runtime.model_error :
      runtime.input_error || (runtime.input === "STALE" ? "카메라 프레임 수신이 지연되고 있습니다" :
      runtime.input !== "READY" ? "프레임 수신 대기 중" :
      view === "overlay" ? "추론 결과 대기 중" : "이 입력에는 해당 카메라 스트림이 없습니다");
    clearFrame(message);
    return;
  }

  if (renderedId !== frame.id) {
    const superseded = () => activeView !== view || revision !== frameRevision || renderedId >= frame.id;
    const response = await fetch(`/api/v1/video/${view}?id=${frame.id}`, {signal: AbortSignal.timeout(3000)});
    if (superseded()) return;
    if (!response.ok) {
      clearFrame("최신 프레임 수신 대기 중");
      return;
    }
    const id = Number(response.headers.get("X-Frame-Id"));
    if (id !== frame.id) return;
    const blob = await response.blob();
    if (superseded()) return;
    const nextUrl = URL.createObjectURL(blob);
    if (view === "overlay") {
      const image = new Image();
      image.src = nextUrl;
      try {
        await image.decode();
      } catch (error) {
        URL.revokeObjectURL(nextUrl);
        if (!superseded()) throw error;
        return;
      }
      if (superseded()) {
        URL.revokeObjectURL(nextUrl);
        return;
      }
    }
    if (frameUrl) URL.revokeObjectURL(frameUrl);
    frameUrl = nextUrl;
    $("preview").src = frameUrl;
    $("preview").hidden = false;
    $("empty").hidden = true;
    renderedId = id;
  }
  const matched = renderedId === frame.id;
  frameGeometry = matched && (view === "rgb" || view === "overlay") ? frame : undefined;
  drawVideoAim();
  const fields = [`프레임 ${renderedId}`];
  if (matched) {
    fields.push(`${frame.width} × ${frame.height}`, `${frame.clock} ${frame.timestamp_s.toFixed(3)} s`);
    if (runtime.source === "OAK") fields.push(`수신 후 ${frame.age_ms} ms`);
    if (view === "overlay") fields.push(`추론 ${frame.inference_ms} ms`, `마스크 ${frame.mask_count}개`);
    if (view === "depth") fields.push(`유효 픽셀 ${frame.valid_percent}%`, "RGB와 미정렬");
  }
  set("frame-meta", fields.join(" · "));
  updateDetections(matched && view === "overlay" ? frame.detections : null);
}

function applyProfile(next, version) {
  profile = next;
  alignmentConfigVersion = version;
  configEdited = false;
  for (const [key, id] of Object.entries(configFields)) $(id).value = profile[key];
  set("version", `적용 버전 ${profile.version}`);
}

function contained(width, height, frame) {
  const scale = Math.min(width / frame.width, height / frame.height);
  const w = frame.width * scale;
  const h = frame.height * scale;
  return {left: (width - w) / 2, top: (height - h) / 2, w, h};
}

function paintAim(context, aim, area, bounds, colors, draft = false) {
  if (!aim) return;
  const [baseWidth, baseHeight] = aim.image_size;
  const sx = area.w / baseWidth;
  const sy = area.h / baseHeight;
  const pixel = ([x, y]) => [area.left + x * sx, area.top + y * sy];
  context.save();
  context.beginPath();
  context.rect(area.left, area.top, area.w, area.h);
  context.clip();
  context.lineWidth = 2;
  context.font = "bold 13px system-ui";
  context.shadowColor = colors.shadow;
  context.shadowBlur = colors.shadow === "transparent" ? 0 : 3;
  const cross = ([x, y], color, caption, size = 8) => {
    context.strokeStyle = context.fillStyle = color;
    context.beginPath();
    context.moveTo(x - size, y);
    context.lineTo(x + size, y);
    context.moveTo(x, y - size);
    context.lineTo(x, y + size);
    context.stroke();
    if (caption) context.fillText(caption, x + 10, y - 8);
  };
  const [x, y] = pixel(aim.active_reference);
  if (!draft) {
    context.lineWidth = 1;
    context.setLineDash([7, 5]);
    context.strokeStyle = colors.exit;
    context.strokeRect(x - bounds.exit_x * sx, y - bounds.exit_y * sy, 2 * bounds.exit_x * sx, 2 * bounds.exit_y * sy);
    context.setLineDash([]);
    context.strokeStyle = colors.enter;
    context.strokeRect(x - bounds.enter_x * sx, y - bounds.enter_y * sy, 2 * bounds.enter_x * sx, 2 * bounds.enter_y * sy);
  }
  const color = draft ? colors.draft : colors.current;
  aim.nozzles.forEach((point, i) => cross(pixel(point), color, `N${i + 1}`));
  if (aim.nozzles.length === 4) {
    context.fillStyle = context.strokeStyle = color;
    context.beginPath();
    context.moveTo(x, y - 7);
    context.lineTo(x + 7, y);
    context.lineTo(x, y + 7);
    context.lineTo(x - 7, y);
    context.closePath();
    context.stroke();
    context.fillText("G", x + 10, y - 8);
  }
  if (!draft) {
    const [rx, ry] = pixel(aim.camera_reference);
    cross([rx, ry], colors.camera, "", 4);
    context.fillText("R", rx + 8, ry + 14);
  }
  context.restore();
}

function drawVideoAim() {
  const canvas = $("video-aim");
  const alignment = snapshot?.simulation.alignment;
  canvas.hidden = !frameGeometry || outage || !alignment;
  viewport.dataset.calibrating = String(!$("click-calibration").disabled && $("click-calibration").checked);
  if (canvas.hidden) return;
  const width = viewport.clientWidth;
  const height = viewport.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  const showTarget = snapshot.dry_run_input === "RGB" && activeView === "overlay" &&
    alignment.sample?.frame_id === frameGeometry.id;
  const centers = activeView === "overlay" ?
    (frameGeometry.detections ?? []).map(detection => detection.mask_center).filter(Boolean) : [];
  const key = JSON.stringify([width, height, ratio, frameGeometry.width, frameGeometry.height,
    alignment.aim, alignment.bounds, proposedAim, centers, showTarget ? [alignment.target_center, alignment.ready] : null]);
  if (key === videoAimKey) return;
  videoAimKey = key;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const context = canvas.getContext("2d");
  context.scale(ratio, ratio);
  const area = contained(width, height, frameGeometry);
  if (centers.length) paintMaskGuides(context, centers, alignment.aim, area, frameGeometry);
  paintAim(context, alignment.aim, area, alignment.bounds, videoColors);
  paintAim(context, proposedAim, area, alignment.bounds, videoColors, true);
  if (showTarget) paintTarget(context, alignment, area, videoColors, !centers.length);
}

function paintMaskGuides(context, centers, aim, area, frame) {
  const [aimX, aimY] = aim.active_reference;
  const [aimWidth, aimHeight] = aim.image_size;
  const reference = [area.left + aimX * area.w / aimWidth, area.top + aimY * area.h / aimHeight];
  const points = centers.map(([x, y]) => [area.left + x * area.w / frame.width, area.top + y * area.h / frame.height]);
  context.save();
  context.beginPath();
  context.rect(area.left, area.top, area.w, area.h);
  context.clip();
  context.beginPath();
  for (const point of points) {
    context.moveTo(...point);
    context.lineTo(...reference);
  }
  context.strokeStyle = "rgba(0, 0, 0, .7)";
  context.lineWidth = 4;
  context.stroke();
  context.strokeStyle = "#fff";
  context.lineWidth = 1.5;
  context.stroke();
  context.fillStyle = "#fff";
  for (const [x, y] of points) {
    context.beginPath();
    context.arc(x, y, 3, 0, Math.PI * 2);
    context.fill();
  }
  context.restore();
}

function paintTarget(context, alignment, area, colors, drawLine = true) {
  const [width, height] = alignment.aim.image_size;
  const point = ([x, y]) => [area.left + x * area.w / width, area.top + y * area.h / height];
  const [x, y] = point(alignment.target_center);
  context.strokeStyle = context.fillStyle = alignment.ready ? colors.ready : colors.pending;
  context.lineWidth = 2;
  if (drawLine) {
    context.beginPath();
    context.moveTo(...point(alignment.aim.active_reference));
    context.lineTo(x, y);
    context.stroke();
  }
  context.beginPath();
  context.arc(x, y, 5, 0, Math.PI * 2);
  context.fill();
}

function drawAlignment(alignment) {
  const sample = alignment?.sample;
  const key = JSON.stringify(alignment && [alignment.aim, alignment.bounds, proposedAim,
    sample ? [alignment.target_center, alignment.ready] : null]);
  if (key !== alignmentKey) {
    alignmentKey = key;
    const canvas = $("alignment");
    const drawing = canvas.getContext("2d");
    drawing.fillStyle = "#f7f7f8";
    drawing.fillRect(0, 0, canvas.width, canvas.height);
    if (alignment) {
      const area = {left: 0, top: 0, w: canvas.width, h: canvas.height};
      paintAim(drawing, alignment.aim, area, alignment.bounds, diagramColors);
      paintAim(drawing, proposedAim, area, alignment.bounds, diagramColors, true);
      if (sample) paintTarget(drawing, alignment, area, diagramColors);
    }
  }
  if (!alignment) return;
  set("alignment-info", sample ?
    `${label(alignment.reason)} · X ${sample.x.toFixed(1)} / Y ${sample.y.toFixed(1)} px · 거리 오차 ${sample.distance_error ?? "미확인"} · 표본 ${alignment.sample_count}` +
      (snapshot?.dry_run_input === "RGB" ? ` · 수신→판정 ${alignment.host_to_decision_ms} ms` : "") :
    label(alignment.reason));
  const individual = alignment.individual_comparison?.map(([x, y], i) => `N${i + 1} (${x}, ${y})`);
  set("individual", individual ? `개별 조준점 비교 오차 · ${individual.join(" · ")} px` : "");
}

function toggleSpacing() {
  const enabled = $("nozzle-profile").value === quad;
  $("spacing-row").hidden = !enabled;
  $("spacing").required = enabled;
}

function loadCalibrationForm(profileId = snapshot.payload.selected_profile) {
  const value = snapshot.payload.profiles[profileId];
  $("nozzle-profile").value = profileId;
  $("offset-x").value = value.offset_x;
  $("offset-y").value = value.offset_y;
  $("spacing").value = value.spacing ?? "";
  $("mount-confirmed").checked = profileId === snapshot.payload.selected_profile && snapshot.payload.mount_confirmed;
  toggleSpacing();
}

function clearDraft() {
  calibrationEdited = false;
  proposedAim = undefined;
  previewPending = false;
  $("aim-preview").hidden = true;
  ++previewSequence;
  clearTimeout(previewTimer);
}

function calibrationEdit() {
  calibrationEdited = true;
  proposedAim = undefined;
  previewPending = true;
  const sequence = ++previewSequence;
  clearTimeout(previewTimer);
  $("aim-preview").hidden = false;
  set("aim-preview", "미리보기 확인 중");
  drawAlignment(snapshot.simulation.alignment);
  drawVideoAim();
  buttons();
  previewTimer = setTimeout(async () => {
    if (sequence !== previewSequence) return;
    if (!$("calibration").checkValidity()) {
      set("aim-preview", "오프셋과 간격을 입력하세요");
      previewPending = false;
      return;
    }
    try {
      const value = await request("/api/v1/calibration/nozzle/preview", "POST", calibrationBody());
      if (sequence !== previewSequence) return;
      proposedAim = value;
      set("aim-preview", `미리보기 · 기준점 (${value.active_reference.join(", ")})` +
        (value.total_spacing_px == null ? "" : ` · 전체 간격 ${value.total_spacing_px} px`));
      drawAlignment(snapshot.simulation.alignment);
      drawVideoAim();
    } catch (error) {
      if (sequence === previewSequence) set("aim-preview", label(error.message));
    } finally {
      if (sequence === previewSequence) {
        previewPending = false;
        buttons();
      }
    }
  }, 170);
}

function calibrationBody() {
  return {session_id: snapshot.session_id, version: calibrationVersion, profile_id: $("nozzle-profile").value,
    mount_confirmed: $("mount-confirmed").checked, offset_x: $("offset-x").valueAsNumber,
    offset_y: $("offset-y").valueAsNumber, spacing: $("nozzle-profile").value === quad ? $("spacing").valueAsNumber : null};
}

function comparison() {
  request("/api/v1/simulation/comparison").then(data => {
    const time = value => value == null ? "미충족" : `${value}초`;
    set("comparison", `합성 ${data.samples}프레임 · 엄격 예시 ${time(data.results.strict_example.first_aligned_sec)} · 적용 정책 ${time(data.results.active_policy.first_aligned_sec)}`);
  }).catch(() => {});
}

function renderDetection(runtime) {
  const available = runtime && !outage;
  const enabled = available && runtime.detection_enabled;
  const toggle = $("detect-toggle");
  const attributes = {
    "aria-disabled": String(!available || busy),
    "data-available": String(Boolean(available))
  };
  if (available) attributes["aria-checked"] = String(enabled);
  for (const [name, value] of Object.entries(attributes)) {
    if (toggle.getAttribute(name) !== value) toggle.setAttribute(name, value);
  }
  const control = $("detection-control");
  const pending = String(detectionPending);
  if (control.getAttribute("aria-busy") !== pending) control.setAttribute("aria-busy", pending);
  badge("ai-status", available ? (enabled ? "AI ON" : "AI OFF") : outage ? "AI 확인 불가" : "AI 확인 중",
    enabled ? (runtime.model_error ? "bad" : "good") : "neutral");
  badge("detection", available ? (enabled ? "켜짐" : "꺼짐") : outage ? "확인 불가" : "확인 중", "neutral");
  set("detection-detail", detectionPending ? "서버 응답 대기 중" :
    !available ? (outage ? "서버 상태를 확인할 수 없습니다" : "서버 상태 확인 중") :
    !enabled ? "추론 일시 중지 · 카메라 입력 유지" :
    runtime.model_error ? "추론 오류" : runtime.model === "LOADING" ? "모델 로딩 중" :
    runtime.previews.overlay ? "추론 결과 수신 중" : "추론 입력 대기 중");
  set("model-error", available ? runtime.model_error : null);
  $("model-error").hidden = !available || !runtime.model_error;
}

function buttons() {
  const {runtime, simulation, operating_mode: mode, flight, payload} = snapshot || {};
  const disabled = !snapshot || outage || busy;
  const simActive = inProgress.has(simulation?.state);
  renderDetection(runtime);
  $("mission-on").disabled = disabled || mode !== "DRY_RUN" || simActive || !runtime.detection_enabled;
  $("mission-off").disabled = disabled || mode !== "DRY_RUN" || (!simActive && simulation?.state !== "FAULT");
  $("fault").disabled = disabled || mode !== "DRY_RUN";
  $("operating-mode").disabled = disabled;
  $("dry-run-input").disabled = disabled || mode !== "DRY_RUN";
  const locked = disabled || simActive || flight?.armed || [2, 3, 4].includes(flight?.landed_state);
  $("save").disabled = locked || !profile;
  for (const id of Object.values(configFields)) $(id).disabled = locked;
  for (const id of ["nozzle-profile", "mount-confirmed", "offset-x", "offset-y", "spacing", "reset-nozzle"]) $(id).disabled = locked;
  $("apply-nozzle").disabled = locked || !calibrationEdited || previewPending || !proposedAim;
  $("save-nozzle").disabled = locked || !payload?.can_save || calibrationEdited;
  $("cancel-nozzle").disabled = disabled || !calibrationEdited;
  $("click-calibration").disabled = locked || !frameGeometry;
  viewport.dataset.calibrating = String(!$("click-calibration").disabled && $("click-calibration").checked);
}

function render(next) {
  const {runtime, simulation, flight, vio, range, spray, payload, target, payload_work: work} = next;
  const newSession = snapshot?.session_id !== next.session_id;
  if (newSession) {
    profile = undefined;
    configEdited = false;
    clearDraft();
    calibrationVersion = undefined;
    clearFrame("프레임 대기 중");
  }
  snapshot = next;
  if (!calibrationEdited && calibrationVersion !== payload.config_version) {
    calibrationVersion = payload.config_version;
    loadCalibrationForm();
    comparison();
  }
  if (!profile || (!configEdited && alignmentConfigVersion !== payload.config_version)) {
    applyProfile(simulation.alignment.bounds, payload.config_version);
  }
  const saved = payload.saved;
  const selected = $("nozzle-profile").value;
  const savedSelection = saved?.selected_profile === quad ? "4노즐" : "1노즐";
  const appliedName = payload.selected_profile === quad ? "4노즐" : "1노즐";
  set("calibration-version", `적용 ${appliedName} v${payload.config_version}` +
    (payload.mount_confirmed ? " · 장착 확인" : " · 장착 확인 대기") +
    (saved ? ` · 저장 ${savedSelection} v${saved.config_version}` : " · 저장값 없음") +
    (selected !== payload.selected_profile ? " · 프로필 선택 편집 중" : ""));
  set("payload-fit", `형태 ${target ? label(target.shape) + (target.valid ? ` · W:H ${target.ratio}` : " · 추정 대기") : "대기"} · 분사 적합성 미검증` +
    (work.followup_candidate ? " · 1노즐 작업 검토 대상" : ""));
  set("payload-reasons", work.reasons.map(label).join(" · "));
  badge("connection", serverName + " 연결됨", "good");
  set("source", runtime.source === "FILE_REPLAY" ? "파일 재생" : "OAK 카메라");
  set("model", runtime.device ? `${label(runtime.model)} · ${runtime.device}` : label(runtime.model));
  set("flight", flight.connected ?
    [flight.family, flight.mode, flight.version, "읽기 전용"].filter(Boolean).join(" · ") :
    flight.error ? "텔레메트리 오류" : "연결 확인 안 됨");
  set("sensors", `${vio.valid ? "유효" : "미검증"} / ${range.valid ?
    range.meters + " m" : range.error ? "포트 오류" : range.signal != null ? "값 무효 또는 지연" : "미검증"}`);
  $("sensors").title = range.error ?? "";
  $("flight").title = flight.estimator_flags != null ? `FC 추정 상태 플래그 ${flight.estimator_flags}` : (flight.error ?? "");
  badge("input", runtime.input === "READY" ? "ready" : label(runtime.input),
    runtime.input === "READY" ? "good" : runtime.input === "STALE" ? "warning" :
    runtime.input === "CONNECTING" ? "neutral" : "bad");
  set("mission", label(simulation.state));
  set("mode", simulation.mode === "SIMULATED_EXTERNAL" ? "외부 제어 (모의)" : "수동 (모의)");
  set("reason", next.operating_mode === "DETECTION" && simulation.reason === "WAITING_FOR_REQUEST"
    ? "Dry Run을 선택하면 모의 임무를 시작할 수 있습니다."
    : label(simulation.reason));
  set("spray", spray.permitted ? "허용" : "차단");
  const capturing = next.operating_mode === "VIDEO_CAPTURE";
  const dryRun = next.operating_mode === "DRY_RUN";
  $("capture-notice").hidden = !capturing || next.ai_flight_control?.enabled !== false;
  $("mission-settings").hidden = capturing;
  badge("run-badge", capturing ? "영상촬영" : dryRun ? "Dry Run" : "Detection", dryRun ? "sim" : "neutral");
  if (!busy) {
    $("fault").value = simulation.fault ?? "";
    $("operating-mode").value = next.operating_mode;
    $("dry-run-input").value = next.dry_run_input;
  }
  const measure = (id, value, unit) => set(id, value == null ? "—" : `${value} ${unit}`);
  measure("capture-fps", runtime.capture_fps, "FPS");
  measure("inference-fps", runtime.detection_enabled ? runtime.inference_fps : null, "FPS");
  measure("p95", runtime.detection_enabled ? runtime.p95_ms : null, "ms");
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
  const hardware = [
    flight.heartbeat_age_ms != null ? `FC heartbeat ${flight.heartbeat_age_ms} ms 전` : "FC heartbeat 미수신",
    flight.battery_voltage_v != null ? `FC 배터리 ${flight.battery_voltage_v} V` : "FC 배터리 미확인",
    range.valid ? `거리 수신 ${range.age_ms} ms 전` : "거리 미검증",
    "밸브 물리 상태 미확인 · 펌프 수동", "QGC / UART 경로 미검증"
  ];
  set("hardware", hardware.join(" · "));
  const host = runtime.sensors.host;
  if (host && !host.error) {
    const percent = value => value == null ? "—" : `${value}%`;
    const temps = Object.entries(host.temperatures_c).map(([name, value]) => `${name} ${value} °C`);
    set("host-metrics", [
      `CPU ${percent(host.cpu_percent)}`, `GPU ${percent(host.gpu_percent)}`,
      `RAM ${host.ram_used_mib ?? "—"}/${host.ram_total_mib ?? "—"} MiB`,
      `전력 모드 ${host.power_mode ?? "미확인"}`, ...temps, "스로틀링 미검증"
    ].join(" · "));
  } else {
    set("host-metrics", "Jetson 지표 수집 대기");
  }
  const perf = runtime.performance;
  if (perf) {
    const stage = (name, values) => values ? `${name} ${values.p50}/${values.p95}/${values.max} ms` : null;
    set("latency", [
      `검출 ${perf.detections_fps ?? "—"} FPS · 송출(${activeView}) ${perf.served_fps[activeView] ?? "—"} FPS`,
      `대기열 ${perf.queue_pending}/${perf.queue_capacity} · 추론 전 덮어쓰기 ${perf.inference_overwritten} · 카메라 시퀀스 누락 ${perf.camera_sequence_gaps} · 입력 오류/재시도 ${perf.capture_retries}`,
      ...[stage("센서→호스트", perf.capture_to_host_ms), stage("호스트→추론 결과", perf.host_to_result_ms),
        stage("호스트→HTTP", perf.host_to_http_ms)].filter(Boolean)
    ].join(" · ") + " (p50/p95/최대)");
  }
  const events = runtime.events.slice(-12).reverse().map(event => [
    label(event.event),
    event.reason ? label(event.reason) : event.action ?? (
      event.version ? "버전 " + event.version : event.startup_ms ? "준비 " + (event.startup_ms / 1000).toFixed(1) + "초" : "")
  ]);
  updateList("events", events, ([title, detail]) => {
    const item = document.createElement("li");
    const heading = document.createElement("b");
    heading.textContent = title;
    item.append(heading, document.createTextNode(detail));
    return item;
  });
  drawAlignment(simulation.alignment);
  buttons();
  return newSession;
}

async function poll() {
  const revision = statusRevision;
  try {
    const next = await request("/api/v1/status");
    if (revision !== statusRevision) return;
    outage = false;
    render(next);
    if (next.operating_mode === "DRY_RUN" && inProgress.has(next.simulation.state)) {
      await request("/api/v1/simulation/heartbeat", "POST", {client_id: clientId, session_id: next.session_id});
    }
    if (revision !== statusRevision) return;
    try {
      await drawFrame(next.runtime);
      buttons();
    } catch {
      if (revision === statusRevision) clearFrame("영상 프레임을 받을 수 없습니다");
    }
  } catch {
    if (revision !== statusRevision) return;
    outage = true;
    badge("connection", serverName + " 연결 끊김", "bad");
    badge("input", "연결 끊김", "bad");
    for (const id of ["model", "source", "flight", "sensors", "mission", "mode", "spray",
                      "capture-fps", "inference-fps", "p95", "quality", "camera", "hardware", "host-metrics", "latency", "payload-fit", "payload-reasons", "calibration-version", "individual"]) set(id, "—");
    set("reason", "서버 상태를 가져올 수 없습니다");
    $("capture-notice").hidden = true;
    badge("run-badge", "확인 불가", "neutral");
    set("alignment-info", "—");
    drawAlignment(null);
    updateList("events", []);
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

function sendCommand(action) {
  return request("/api/v1/" + action, "POST", {
    client_id: clientId, session_id: snapshot.session_id, request_id: crypto.randomUUID()
  });
}

function command(action) {
  return perform(async () => {
    const result = await sendCommand(action);
    if (result.status === "PENDING") notify("모의 임무 요청을 접수했습니다");
  });
}

$("detect-toggle").addEventListener("click", () => perform(async () => {
  const action = snapshot.runtime.detection_enabled ? "disable" : "enable";
  detectionPending = true;
  renderDetection(snapshot.runtime);
  try {
    await sendCommand("detection/" + action);
    const next = await request("/api/v1/status");
    ++statusRevision;
    outage = false;
    render(next);
    if (activeView === "overlay") {
      clearFrame(next.runtime.detection_enabled ? "추론 결과 대기 중" : "AI 탐지가 꺼져 있습니다");
    }
  } finally {
    detectionPending = false;
  }
}));

for (const [id, action] of Object.entries({"mission-on": "mission/enable", "mission-off": "mission/disable"})) {
  $(id).addEventListener("click", () => command(action));
}

function positionTabIndicator() {
  const selected = tabs.querySelector('[aria-pressed="true"]');
  tabs.style.setProperty("--active-left", selected.offsetLeft + "px");
  tabs.style.setProperty("--active-width", selected.offsetWidth + "px");
}

for (const button of viewButtons) {
  button.addEventListener("click", () => {
    if (activeView === button.dataset.view) return;
    activeView = button.dataset.view;
    for (const item of viewButtons) item.setAttribute("aria-pressed", String(item === button));
    positionTabIndicator();
    clearFrame(outage ? "서버 연결 대기 중" : "프레임 수신 대기 중");
    const revision = frameRevision;
    if (snapshot && !outage) drawFrame(snapshot.runtime).catch(() => {
      if (revision === frameRevision) clearFrame("영상 프레임을 받을 수 없습니다");
    });
  });
}
new ResizeObserver(positionTabIndicator).observe(tabs);
$("fault").addEventListener("change", () => perform(() =>
  request("/api/v1/simulation/fault", "POST", {fault: $("fault").value || null, session_id: snapshot.session_id})));
$("profile").addEventListener("input", () => { configEdited = true; });
$("profile").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const body = {version: profile.version, config_version: alignmentConfigVersion, session_id: snapshot.session_id};
    for (const [key, id] of Object.entries(configFields)) body[key] = key === "method" ? $(id).value : Number($(id).value);
    try {
      await request("/api/v1/config/alignment", "PATCH", body);
      configEdited = false;
      render(await request("/api/v1/status"));
      notify("모의 정렬 설정을 적용했습니다");
    } catch (error) {
      if (error.message === "CONFIG_VERSION_MISMATCH") {
        configEdited = false;
        render(await request("/api/v1/status"));
      }
      throw error;
    }
  });
});
function setMode() {
  return perform(async () => {
    try {
      await request("/api/v1/mode", "POST", {session_id: snapshot.session_id,
        mode: $("operating-mode").value, input: $("dry-run-input").value});
      const next = await request("/api/v1/status");
      ++statusRevision;
      render(next);
      drawVideoAim();
    } finally {
      $("operating-mode").value = snapshot.operating_mode;
      $("dry-run-input").value = snapshot.dry_run_input;
    }
  });
}
$("operating-mode").addEventListener("change", setMode);
$("dry-run-input").addEventListener("change", setMode);

$("nozzle-profile").addEventListener("change", () => {
  loadCalibrationForm($("nozzle-profile").value);
  calibrationEdit();
});
for (const id of ["offset-x", "offset-y", "spacing", "mount-confirmed"]) $(id).addEventListener("input", calibrationEdit);
$("reset-nozzle").addEventListener("click", () => {
  $("offset-x").value = 0;
  $("offset-y").value = 0;
  $("spacing").value = $("nozzle-profile").value === quad ? 100 : "";
  calibrationEdit();
});
$("cancel-nozzle").addEventListener("click", () => {
  clearDraft();
  calibrationVersion = undefined;
  render(snapshot);
  drawVideoAim();
});
$("calibration").addEventListener("submit", event => {
  event.preventDefault();
  if ($("apply-nozzle").disabled) return;
  perform(async () => {
    try {
      await request("/api/v1/calibration/nozzle/apply", "POST", calibrationBody());
    } catch (error) {
      if (error.message === "CONFIG_VERSION_MISMATCH") {
        clearDraft();
        calibrationVersion = undefined;
        configEdited = false;
        render(await request("/api/v1/status"));
        drawVideoAim();
      }
      throw error;
    }
    clearDraft();
    configEdited = false;
    calibrationVersion = undefined;
    render(await request("/api/v1/status"));
    drawVideoAim();
    notify("모의 보정을 적용했습니다");
  });
});
$("save-nozzle").addEventListener("click", () => perform(async () => {
  if (calibrationEdited) return;
  await request("/api/v1/calibration/nozzle/save", "POST", {session_id: snapshot.session_id, version: calibrationVersion});
  render(await request("/api/v1/status"));
  notify("적용 보정을 저장했습니다");
}));
$("click-calibration").addEventListener("input", buttons);
viewport.addEventListener("click", event => {
  if ($("click-calibration").disabled || !$("click-calibration").checked) return;
  const rect = viewport.getBoundingClientRect();
  const area = contained(viewport.clientWidth, viewport.clientHeight, frameGeometry);
  const x = (event.clientX - rect.left - viewport.clientLeft - area.left) / area.w;
  const y = (event.clientY - rect.top - viewport.clientTop - area.top) / area.h;
  if (x < 0 || x >= 1 || y < 0 || y >= 1) return;
  const aim = snapshot.payload.aim;
  $("nozzle-panel").open = true;
  $("offset-x").value = Math.round(x * aim.image_size[0] - aim.camera_reference[0]);
  $("offset-y").value = Math.round(y * aim.image_size[1] - aim.camera_reference[1]);
  calibrationEdit();
});
$("video-fullscreen").addEventListener("click", () => {
  const change = document.fullscreenElement ? document.exitFullscreen() : viewport.requestFullscreen();
  change.catch(() => notify("전체화면을 열 수 없습니다"));
});
new ResizeObserver(drawVideoAim).observe(viewport);
poll();
