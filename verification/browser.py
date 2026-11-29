import json
from sys import argv
from time import monotonic, sleep
from urllib.request import urlopen
from websocket import create_connection

debug_port = int(argv[1]) if len(argv) > 1 else 9229
dashboard_port = int(argv[2]) if len(argv) > 2 else 8766
with urlopen(f"http://127.0.0.1:{debug_port}/json/list") as response:
    url = f"http://127.0.0.1:{dashboard_port}/"
    page = next(item for item in json.load(response) if item["type"] == "page" and item["url"] == url)
socket = create_connection(page["webSocketDebuggerUrl"], suppress_origin=True, timeout=10)
counter = 0
issues = []
def cdp(method, **params):
    global counter
    counter += 1
    socket.send(json.dumps({"id": counter, "method": method, "params": params}))
    while True:
        item = json.loads(socket.recv())
        if item.get("method") == "Runtime.exceptionThrown":
            issues.append(item["params"])
        if item.get("id") == counter:
            assert "error" not in item, item
            return item.get("result", {})
def js(expression):
    value = cdp("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True, userGesture=True)
    assert "exceptionDetails" not in value, value
    return value.get("result", {}).get("value")
def eventually(expression, timeout=10):
    end = monotonic() + timeout
    while monotonic() < end:
        if js(expression):
            return
        sleep(.12)
    raise AssertionError(expression)
def input_value(id, value, event="input"):
    js(f"""document.getElementById('{id}').value = {json.dumps(value)};
           document.getElementById('{id}').dispatchEvent(new Event('{event}', {{bubbles:true}}));""")
def hover_control(selector, transform):
    element = f"document.querySelector({json.dumps(selector)})"
    x, y = js(f"""(() => {{
        const control = {element};
        control.scrollIntoView({{block: "center"}});
        const {{left, top, width, height}} = control.getBoundingClientRect();
        return [left + width / 2, top + height / 2];
    }})()""")
    cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    eventually(f"{element}.matches(':hover') && ({transform})")
cdp("Runtime.enable")
cdp("Network.enable")
cdp("Emulation.setDeviceMetricsOverride", width=1365, height=900, deviceScaleFactor=1, mobile=False)
eventually("document.querySelector('#connection').textContent === 'Jetson 연결됨' && !document.querySelector('#video-aim').hidden")
assert js("document.querySelector('#input').textContent === 'ready'")
assert js(r"""(() => {
    const [r, g, b] = getComputedStyle(document.querySelector('#detect-toggle'), '::before')
        .backgroundColor.match(/\d+/g).map(Number);
    return g > r && g > b;
})()""")
hover_x, hover_y = js("""(() => {
    const {x, y, width, height} = document.querySelector('[data-view=overlay]').getBoundingClientRect();
    return [x + width / 2, y + height / 2];
})()""")
cdp("Input.dispatchMouseEvent", type="mouseMoved", x=hover_x, y=hover_y)
eventually("getComputedStyle(document.querySelector('[data-view=overlay]')).backgroundColor === 'rgb(233, 233, 235)'")
eventually("new DOMMatrix(getComputedStyle(document.querySelector('[data-view=overlay]')).transform).a > 1.04")
cdp("Input.dispatchMouseEvent", type="mouseMoved", x=1, y=1)
assert js("snapshot.operating_mode === 'DETECTION' && document.querySelector('#mission-on').disabled")
hover_control("#operating-mode", "new DOMMatrix(getComputedStyle($('operating-mode')).transform).a > 1.01")
hover_control("#mission-on", "getComputedStyle($('mission-on')).cursor === 'not-allowed' && getComputedStyle($('mission-on')).transform === 'none'")
assert js("snapshot.payload.aim.nozzles.length === 1 && document.querySelector('#spacing-row').hidden")
assert js("!document.querySelector('#nozzle-panel').open && document.querySelector('#detect-toggle').ariaChecked === 'true'")
hover_control("#nozzle-panel summary", "new DOMMatrix(getComputedStyle(document.querySelector('#nozzle-panel summary')).transform).a > 1.01")
js("document.querySelector('#nozzle-panel summary').click()")
eventually("document.querySelector('#nozzle-panel').open")
hover_control("#offset-x", "new DOMMatrix(getComputedStyle($('offset-x')).transform).a > 1.01")
js("$('offset-x').focus()")
eventually("document.activeElement === $('offset-x') && getComputedStyle($('offset-x')).boxShadow !== 'none'")
js("$('offset-x').blur()")
input_value("nozzle-profile", "quad_nozzle_linear", "change")
input_value("offset-x", 40)
input_value("offset-y", 80)
input_value("spacing", 100)
eventually("proposedAim?.nozzles.length === 4 && !document.querySelector('#apply-nozzle').disabled")
assert js("proposedAim.nozzles.map(p=>p[0]).join(',') === '210,310,410,510' && snapshot.payload.aim.active_reference[0] === 320")
js("document.querySelector('#cancel-nozzle').click()")
eventually("document.querySelector('#spacing-row').hidden && !proposedAim")
input_value("nozzle-profile", "quad_nozzle_linear", "change")
input_value("offset-x", 40)
input_value("offset-y", 80)
input_value("spacing", 100)
eventually("proposedAim?.nozzles.length === 4 && !document.querySelector('#apply-nozzle').disabled")
js("document.querySelector('#mount-confirmed').click();")
eventually("proposedAim?.nozzles.length === 4 && !document.querySelector('#apply-nozzle').disabled")
js("document.querySelector('#apply-nozzle').click()")
eventually("snapshot.payload.aim.active_reference.join(',') === '360,320' && snapshot.payload.mount_confirmed && !busy")
assert js("snapshot.payload.saved === null && snapshot.simulation.alignment.aim.config_version === snapshot.payload.config_version")
js("document.querySelector('#save-nozzle').click()")
eventually("snapshot.payload.saved?.selected_profile === 'quad_nozzle_linear' && !busy")
input_value("operating-mode", "DRY_RUN", "change")
eventually("snapshot.operating_mode === 'DRY_RUN' && !document.querySelector('#mission-on').disabled")
hover_control("#mission-on", "new DOMMatrix(getComputedStyle($('mission-on')).transform).a > 1.04")
js("document.querySelector('#mission-on').click()")
eventually("snapshot.simulation.alignment.sample && !snapshot.spray.permitted")
hover_control("#mission-off", "new DOMMatrix(getComputedStyle($('mission-off')).transform).a > 1.04")
assert js("""const report = snapshot.simulation.alignment;
             report.target_center.every((v,i) => v === report.aim.active_reference[i] + [report.sample.x,report.sample.y][i]);""")
assert js("snapshot.simulation.alignment.individual_comparison.length === 4")
js("document.querySelector('[data-view=overlay]').click()")
eventually("activeView === 'overlay' && frameGeometry?.mask_count > 0")
has_aim_line = """(() => {
    const center = frameGeometry?.detections?.find(detection => detection.mask_center)?.mask_center;
    if (!center || frameGeometry.id !== renderedId || !document.querySelector('#preview').complete) return false;
    const {active_reference: [x, y], image_size: [width, height]} = snapshot.payload.aim;
    const area = contained(viewport.clientWidth, viewport.clientHeight, frameGeometry);
    const midX = area.left + (center[0] / frameGeometry.width + x / width) * area.w / 2;
    const midY = area.top + (center[1] / frameGeometry.height + y / height) * area.h / 2;
    const pixel = document.querySelector('#video-aim').getContext('2d')
        .getImageData(Math.floor(midX * devicePixelRatio), Math.floor(midY * devicePixelRatio), 1, 1).data;
    return pixel[3] > 185 && pixel[0] > 185 && pixel[1] > 185 && pixel[2] > 185;
})()"""
eventually(has_aim_line)
input_value("operating-mode", "VIDEO_CAPTURE", "change")
eventually("!busy && snapshot.operating_mode === 'VIDEO_CAPTURE' && !$('capture-notice').hidden")
assert js("snapshot.ai_flight_control.enabled === false && snapshot.runtime.detection_enabled")
assert js("$('mission-settings').hidden && snapshot.simulation.state === 'STANDBY'")
eventually(has_aim_line)
input_value("operating-mode", "DRY_RUN", "change")
eventually("!busy && snapshot.operating_mode === 'DRY_RUN' && !$('mission-on').disabled")
assert js("snapshot.simulation.state === 'STANDBY'")
js("$('mission-on').click()")
eventually("snapshot.simulation.alignment.sample && !snapshot.spray.permitted")
js("document.querySelector('#video-fullscreen').click()")
eventually("document.fullscreenElement === viewport && !document.querySelector('#video-aim').hidden")
assert js("snapshot.payload.aim.active_reference.join(',') === '360,320'")
js("document.exitFullscreen()")
eventually("!document.fullscreenElement")
for width in (768, 390, 320):
    cdp("Emulation.setDeviceMetricsOverride", width=width, height=844, deviceScaleFactor=2, mobile=True)
    eventually(f"window.innerWidth === {width} && document.querySelector('#video-aim').width > 500")
    assert js(f"document.documentElement.scrollWidth === {width}")
    assert js("document.querySelector('.controls').offsetTop > document.querySelector('.video-panel').offsetTop")
    assert js("snapshot.payload.aim.active_reference.join(',') === '360,320'")
cdp("Emulation.setDeviceMetricsOverride", width=1365, height=900, deviceScaleFactor=1, mobile=False)
cdp("Network.emulateNetworkConditions", offline=True, latency=0, downloadThroughput=0, uploadThroughput=0)
eventually("outage && document.querySelector('#apply-nozzle').disabled && document.querySelector('#detect-toggle').ariaDisabled === 'true'")
sleep(8.4)
cdp("Network.emulateNetworkConditions", offline=False, latency=0, downloadThroughput=-1, uploadThroughput=-1)
eventually("!outage && snapshot.simulation.reason === 'SESSION_EXPIRED'")
assert js("snapshot.simulation.mode === 'MANUAL' && !snapshot.spray.permitted")
js("document.querySelector('#detect-toggle').click()")
eventually("!busy && !snapshot.runtime.detection_enabled && document.querySelector('#preview').hidden && document.querySelector('#detect-toggle').ariaChecked === 'false'")
js("document.querySelector('#detect-toggle').click()")
eventually("!busy && snapshot.runtime.detection_enabled && document.querySelector('#detect-toggle').ariaChecked === 'true'")
eventually(has_aim_line, timeout=30)
assert not issues, issues
print("Chrome passed Detection/Video Capture/Dry Run, preview/cancel/apply/save, 1×4, RGB overlays, fullscreen, mobile, offline lease expiry/reconnect, Detection OFF/ON")
