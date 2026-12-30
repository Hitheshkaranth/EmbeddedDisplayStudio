"""Deterministic .edsui -> QML backend; independent of designer widgets."""
from __future__ import annotations
import json
import os
import re

from designer.palette.widget_registry import clamp_property
from typing import Any

from designer.model.project import parse_threshold


POSITIONERS = ("Row", "Column", "Grid")

# ---------------------------------------------------------------------------
# Thresholds -> visual state
#
# A binding carries optional warning / critical thresholds. For widgets that
# have a categorical state property the generator derives that property from
# the bound value; for widgets that draw their own threshold marks it hands
# the numbers straight to those properties. Everything else keeps the
# thresholds in the manifest only (the runtime raises the alarm; the widget
# does not change).
# ---------------------------------------------------------------------------

# type -> (state property, (normal, warning, critical) values)
STATE_PROPERTIES = {
    "ShValueTile": ("state", ("ok", "warn", "fault")),
    "ShStatDot": ("state", ("ok", "warn", "fault")),
    "ShDataField": ("severity", ("advisory", "caution", "warning")),
    "ShAnnunciator": ("severity", ("advisory", "caution", "warning")),
}

# type -> severity -> op -> numeric property that draws the mark. Only
# operators the widget's own comparison agrees with are listed: a gauge
# paints its warning arc from ``thresholdWarning`` upward, so a ``< 10``
# threshold has no honest place on it and stays manifest-only.
THRESHOLD_PROPERTIES = {
    "ShGauge": {"warning": {">": "thresholdWarning", ">=": "thresholdWarning"},
                "critical": {">": "thresholdFault", ">=": "thresholdFault"}},
    "ShEngineGauge": {"warning": {">": "cautionHigh", ">=": "cautionHigh"}},
    "ShEngineBar": {"warning": {">": "cautionValue", ">=": "cautionValue"},
                    "critical": {">": "warningValue", ">=": "warningValue"}},
    "ShNumDisplay": {"warning": {">": "warningHigh", ">=": "warningHigh",
                                 "<": "warningLow", "<=": "warningLow"},
                     "critical": {">": "faultHigh", ">=": "faultHigh",
                                  "<": "faultLow", "<=": "faultLow"}},
}

# Widgets whose bindable property is a series or a list, not a scalar. The
# runtime (gui/hmi_loader/tagengine.py) serves these from Bus.history() and
# Bus.activeAlarms; pushing them through Bus.value() would bind an array
# property to a number.
SERIES_PROPERTIES = {("ShTrendChart", "data"), ("ShAlarmTable", "alarms")}

# Signal name as the model stores it -> QML handler name.
def _handler(signal: str) -> str:
    return "on" + signal[:1].upper() + signal[1:]


def _state_fallback(prop: str) -> str:
    """The Bus.value() fallback for a control's state property."""
    return "false" if prop == "checked" else "0"


class QmlGenerationError(ValueError):
    pass


def _literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    text = str(value)
    if re.fullmatch(r"(?:Image\.|Qt\.|Text\.|Grid\.)[A-Za-z0-9_.]+", text):
        return text
    return json.dumps(text, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Simulation tag table
#
# Each entry maps a "sim.*" tag name to:
#   (lo, hi, phase_rad, slow, integer_only)
#
#   slow         – uses _ts (5× slower clock) for gradual variation.
#                  Good for altitude, fuel, baro, OAT.
#   integer_only – wraps result in Math.round() so no decimal is shown.
#
# Usage in project.edsui:
#   Store the tag name (e.g. "sim.pitch") as the property *value* string.
#   The generator detects any property value starting with "sim." and
#   replaces it with the corresponding osc() / osc_slow() QML expression.
#   This survives Studio round-trips because it lives in `properties`, not
#   in `bindings` (which the Studio UI does not currently expose).
#
# Altitude and ground_speed share phase 0.30 so they rise/fall together.
# ---------------------------------------------------------------------------
_SIM_TAGS: dict[str, tuple] = {
    # tag                   lo        hi      phase   slow   integer
    "sim.pitch":          (-20.0,    20.0,   0.00,  False, False),
    "sim.roll":           (-30.0,    30.0,   1.10,  False, False),
    "sim.ias":            ( 60.0,   200.0,   0.40,  False, False),
    "sim.ground_speed":   ( 80.0,   180.0,   0.30,  False, True ),  # integer only
    "sim.altitude":       (1000.0,  5000.0,  0.30,  True,  True ),  # slow + integer
    "sim.heading":        (  0.0,   359.0,   0.60,  True,  True ),  # slow + integer
    "sim.heading_bug":    (  0.0,   359.0,   0.90,  True,  False),
    "sim.vsi":            (-1500.0, 1500.0,  1.20,  False, False),
    "sim.fd_pitch":       (-10.0,    10.0,   0.20,  False, False),
    "sim.fd_roll":        (-15.0,    15.0,   0.80,  False, False),
    "sim.turn_rate":      ( -3.0,     3.0,   0.30,  True,  False),
    "sim.slip":           ( -1.0,     1.0,   1.70,  False, False),
    "sim.n1_eng1":        ( 50.0,    95.0,   0.00,  False, False),
    "sim.n1_eng2":        ( 50.0,    95.0,   0.70,  False, False),
    "sim.oil_press_eng1": ( 20.0,    80.0,   0.00,  False, False),
    "sim.oil_press_eng2": ( 20.0,    80.0,   1.50,  False, False),
    "sim.oil_temp_eng1":  ( 30.0,    90.0,   0.50,  False, False),
    "sim.oil_temp_eng2":  ( 30.0,    90.0,   1.00,  False, False),
    "sim.fuel_left":      ( 10.0,    90.0,   0.00,  True,  False),
    "sim.fuel_right":     ( 10.0,    90.0,   0.40,  True,  False),
    "sim.fuel2_left":     (  5.0,    80.0,   1.00,  True,  False),
    "sim.fuel2_right":    (  5.0,    80.0,   1.60,  True,  False),
    "sim.oat":            (-20.0,    40.0,   2.00,  True,  True ),
    "sim.wind_speed":     (  0.0,    50.0,   1.30,  False, True ),
    "sim.baro":           ( 29.50,   30.50,  0.90,  True,  True ),
    "sim.low_fuel":       (  0.0,     1.0,   2.50,  False, False),  # boolean flash
    # PFD takeoff / climb
    "sim.gear_down":      (  0.0,     1.0,   1.50,  False, True ),   # boolean flash
    "sim.flaps_lit":      (  0.0,     1.0,   0.80,  False, True ),   # boolean flash
    "sim.gear_lit":       (  0.0,     1.0,   0.50,  False, True ),   # boolean flash
    "sim.toga_lit":       (  0.0,     1.0,   0.30,  False, True ),   # boolean flash
    "sim.sls_lit":        (  0.0,     1.0,   2.00,  False, True ),   # rarely flashes
    "sim.fd_active":      (  0.0,     1.0,   0.10,  False, True ),   # always on
    "sim.fd_mode":        (  0.0,     1.0,   0.00,  False, False),   # string: FD/NAV/LOC
    "sim.ground_distance":(   0.0,   100.0,   0.50,  True,  True ),   # NM, slow climb
    "sim.true_air_speed": (  80.0,   300.0,   0.45,  False, True ),   # TAS
    "sim.oat_alt":        (-60.0,    -30.0,   0.50,  True,  True ),   # cold at altitude
    "sim.fuel_pct":       ( 20.0,    95.0,   0.00,  True,  True ),   # fuel percentage
}

# A drive cycle rather than a sweep: sixty seconds that idle, pull away
# through the gears, cruise, sprint to the redline, brake and stop, so a
# cluster on the bench moves the way a car moves. Every value is a function
# of the page clock; see _CAR_JS. The tag names are what a widget property
# or binding carries ("sim.car.rpm").
CAR_TAGS = ("speed", "rpm", "rpm_k", "gear", "gear_step", "fuel_pct", "fuel_l", "range_km",
            "coolant_c", "batt_v", "ambient_c", "trip_km", "drive_mode", "turn_left",
            "turn_right", "low_beam", "high_beam", "oil_warn", "check_engine", "soc_pct",
            "batt_a", "trip_mi", "odo_mi", "tp_fl", "tp_fr", "tp_rl", "tp_rr")
for _name in CAR_TAGS:
    _SIM_TAGS["sim.car." + _name] = (0.0, 0.0, 0.0, False, False)

_CAR_JS = """    // ── Drive cycle (sim.car.*): one 60 s lap of a real drive ──────────────
    function _ease(a, b, f) { f = Math.max(0, Math.min(1, f)); f = f * f * (3 - 2 * f); return a + (b - a) * f }
    function carSpeed(t) {
        if (t < 3)  return 0;
        if (t < 15) return _ease(0, 110, (t - 3) / 12);
        if (t < 25) return 110 + 3 * Math.sin((t - 15) * 1.3);
        if (t < 31) return _ease(110, 137, (t - 25) / 6);
        if (t < 33) return 137;
        if (t < 40) return _ease(137, 45, (t - 33) / 7);
        if (t < 48) return 45 + 2 * Math.sin((t - 40) * 2.0);
        if (t < 55) return _ease(45, 0, (t - 48) / 7);
        return 0;
    }
    // The sprint (25..33 s) is a kickdown: the box holds fourth and the
    // needle climbs into the redline before it lets go.
    function carGearStep(v, t) {
        if (t >= 25 && t < 33.5) return 4;
        return v < 1 ? 0 : v < 25 ? 1 : v < 50 ? 2 : v < 80 ? 3 : v < 115 ? 4 : 5;
    }
    function carRpm(t, v) {
        if (v < 1) return 850 + 40 * Math.sin(t * 7);
        var g = carGearStep(v, t);
        var lo = [0, 0, 25, 50, 80, 115][g];
        var hi = [0, 25, 50, 80, 115, 160][g];
        if (g === 4 && t >= 25 && t < 33.5) hi = 140;   // held gear: 137 km/h sits at ~7000 rpm
        var accelerating = carSpeed(t + 0.2) > v + 0.05;
        var span = accelerating ? 5900 : 3800;
        return Math.min(7600, 1100 + (v - lo) / (hi - lo) * span + 60 * Math.sin(t * 9));
    }
    function car(key) {
        var t = root._t % 60, v = carSpeed(t), rpm = carRpm(t, v), lap = Math.floor(root._t / 60);
        var moving = v >= 1, running = true;
        switch (key) {
        case "speed":        return Math.round(v);
        case "rpm":          return Math.round(rpm);
        case "rpm_k":        return rpm / 1000;
        case "gear":         return t < 2 ? "P" : (moving || t > 3) ? "D" : "N";
        case "gear_step":    return carGearStep(v, t);
        case "fuel_l":       return Math.max(5, 58 - lap * 0.6 - t * 0.01);
        case "fuel_pct":     return Math.max(5, 58 - lap * 0.6 - t * 0.01) / 70 * 100;
        case "range_km":     return Math.round(Math.max(5, 58 - lap * 0.6 - t * 0.01) * 7.2);
        case "coolant_c":    return 50 + 40 * (1 - Math.exp(-(root._t) / 25)) + 1.5 * Math.sin(t * 0.7);
        case "batt_v":       return (moving ? 14.1 : 13.5) + 0.15 * Math.sin(t * 3);
        case "ambient_c":    return -14;
        case "trip_km":      return (352 + lap * 1.2 + t * 0.02).toFixed(1);
        case "drive_mode":   return (t >= 40 && t < 55) ? 0 : (t >= 25 && t < 33) ? 2 : 1;
        case "turn_left":    return (t >= 10 && t < 16) || (t >= 40 && t < 46);
        case "turn_right":   return (t >= 20 && t < 24);
        case "low_beam":     return true;
        case "high_beam":    return t >= 25 && t < 33;
        case "oil_warn":     return false;
        case "check_engine": return false;
        case "soc_pct":      return Math.max(10, 60 - lap * 2 - t * 0.03);
        case "batt_a":       return Math.round(moving ? 120 + rpm / 20 : 12);
        case "trip_mi":      return (8888.8 + lap * 0.7 + t * 0.012).toFixed(1);
        case "odo_mi":       return String(888888 + lap);
        case "tp_fl":        return 2.6; case "tp_fr": return 2.5; case "tp_rl": return 1.6 + 0.02 * Math.sin(t); case "tp_rr": return 2.2;
        }
        return 0;
    }
"""

# Injected into the root Rectangle whenever any sim.* property value is found.
# _t  ticks at 20 Hz – fast oscillation (attitude, IAS, heading …).
# _ts ticks at  4 Hz – slow oscillation (altitude, fuel, baro, OAT …).
_SIM_CLOCK_BLOCK = """\

    // ── Simulation clock injected by qml_generator (sim.* property values) ──
    property real _t: 0.0
    property real _ts: 0.0

    Timer {
        id: _simClock
        interval: 50
        repeat: true
        running: true
        onTriggered: { root._t += 0.05; root._ts += 0.01 }
    }

    // Fast sweep – attitude, speeds, heading, VSI, engines …
    function osc(lo, hi, phase) {
        return lo + (hi - lo) * (0.5 + 0.5 * Math.sin(root._t + phase))
    }

    // Slow sweep – altitude, fuel quantity, baro, OAT (5x slower period).
    function osc_slow(lo, hi, phase) {
        return lo + (hi - lo) * (0.5 + 0.5 * Math.sin(root._ts + phase))
    }
""" + _CAR_JS + """    // ────────────────────────────────────────────────────────────────────────"""


def _sim_expression(tag: str) -> str:
    """Return the QML expression for a sim.* tag.

    Slow  → osc_slow()   (altitude, fuel, baro, OAT)
    Fast  → osc()        (everything else)
    Bool  → sign-cross   (low_fuel annunciator)
    Int   → Math.round() wrapper (ground_speed)
    """
    if tag.startswith("sim.car."):
        return f'car("{tag[len("sim.car."):]}")'
    lo, hi, phase, slow, integer = _SIM_TAGS[tag]
    if tag == "sim.low_fuel":
        return f"(Math.sin(root._t + {phase}) > 0)"
    fn = "osc_slow" if slow else "osc"
    expr = f"{fn}({lo}, {hi}, {phase})"
    if integer:
        expr = f"Math.round({expr})"
    return expr


def _page_has_sim(page) -> bool:
    """Return True when any widget property value is a sim.* tag."""
    for widget in page.widgets:
        for w in widget.walk():
            # Check property values (primary path, survives Studio round-trips)
            for v in w.properties.values():
                if isinstance(v, str) and v in _SIM_TAGS:
                    return True
            # Also check bindings (legacy path, for hand-edited .edsui files)
            for b in w.bindings.values():
                if b.tag in _SIM_TAGS:
                    return True
    return False


class QmlGenerator:
    def __init__(self, registry):
        self.registry = registry

    def generate(self, project, project_dir: str = "", known_tags=None) -> dict[str, str]:
        issues = project.validate(self.registry, project_dir, known_tags)
        if issues:
            raise QmlGenerationError("\n".join(str(issue) for issue in issues))
        output = {}
        # The host comes first so write() returns it first and the workspace
        # makes it the manifest entry. A single page needs no host: its own
        # file is the entry, exactly as before pages could navigate.
        if len(project.pages) > 1:
            output["App.qml"] = self._host(project)
        for page in project.pages:
            output[self._page_file(page)] = self._page(project, page)
        return output

    @staticmethod
    def _page_file(page) -> str:
        # validate() has already rejected names outside [A-Za-z0-9_ ]; the
        # strip here keeps the file name inside output_dir regardless.
        stem = re.sub(r"[^A-Za-z0-9_]", "", page.name) or page.id
        return f"{stem}.qml"

    def _host(self, project) -> str:
        """App.qml: a Loader that shows one page and swaps on navigateRequested."""
        files = ", ".join(f"{_literal(page.id)}: {_literal(self._page_file(page))}"
                          for page in project.pages)
        first = project.pages[0].id
        return "\n".join([
            "// Generated from .edsui; edit the source model, not this file.",
            "import QtQuick 2.15", "",
            "Rectangle {", "    id: app",
            f"    width: {project.screen.width}",
            f"    height: {project.screen.height}",
            f"    color: {_literal(project.screen.background)}",
            "    // Page id -> generated file; navigate actions name the id.",
            f"    readonly property var pages: ({{{files}}})",
            f"    property string currentPage: {_literal(first)}",
            "    function navigate(pageId) {",
            "        if (pages[pageId] !== undefined) currentPage = pageId",
            "    }",
            "    Loader {",
            "        id: pageLoader",
            "        anchors.fill: parent",
            "        source: app.pages[app.currentPage]",
            "        onLoaded: item.navigateRequested.connect(app.navigate)",
            "    }",
            "}", "",
        ])

    def write(self, project, output_dir: str, project_dir: str = "", known_tags=None):
        generated = self.generate(project, project_dir, known_tags)
        os.makedirs(output_dir, exist_ok=True)
        for filename, content in generated.items():
            path = os.path.join(output_dir, filename)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        return [os.path.join(output_dir, name) for name in generated]

    def _page(self, project, page) -> str:
        lines = ["// Generated from .edsui; edit the source model, not this file.",
                 "import QtQuick 2.15", "import QtQuick.Controls 2.15",
                 "import QtQuick.Layouts 1.15", "import Shadcn 1.0", "",
                 "Rectangle {", "    id: root",
                 f"    width: {project.screen.width}",
                 f"    height: {project.screen.height}",
                 f"    color: {_literal(project.screen.background)}"]
        # A multi-page design is hosted by App.qml (see _host); each page asks
        # the host to switch by emitting this signal with the target page id.
        if len(project.pages) > 1:
            lines.append("    signal navigateRequested(string pageId)")

        # Inject the simulation clock whenever any widget carries a sim.* value.
        if _page_has_sim(page):
            lines.append(_SIM_CLOCK_BLOCK)

        for widget in page.widgets:
            lines.extend(self._widget(widget, 1))
        lines.extend(["}", ""])
        return "\n".join(lines)

    def _widget(self, widget, depth, parent_type=""):
        definition = self.registry.get(widget.type)
        indent = "    " * depth
        lines = ["", f"{indent}{definition.qml_component} {{", f"{indent}    id: {widget.id}"]
        for key in ("x", "y", "width", "height"):
            if key in ("x", "y") and parent_type in POSITIONERS:
                continue
            value = widget.geometry[key]
            value = int(value) if float(value).is_integer() else value
            lines.append(f"{indent}    {key}: {value}")
        if widget.z:
            lines.append(f"{indent}    z: {widget.z}")
        aliases = {
            ("ShValueTile", "title"): "label",
            ("ShGauge", "minimum"): "minValue",
            ("ShGauge", "maximum"): "maxValue",
            ("Text", "fontSize"): "font.pixelSize",
            ("Text", "bold"): "font.bold",
            ("Rectangle", "borderColor"): "border.color",
            ("Rectangle", "borderWidth"): "border.width",
            ("ShCard", "borderColor"): "border.color",
            ("ShCard", "borderWidth"): "border.width",
            # Rectangle has a gradient of its own; ShCard's switch is this.
            ("ShCard", "gradient"): "fillGradient",
            ("ShTabs", "tabs"): "model",
            ("ShSelect", "options"): "model",
            ("ShToggle", "onLabel"): "onText",
            ("ShToggle", "offLabel"): "offText",
            ("ShStatDot", "active"): "state",
            ("ShStatDot", "value"): "state",
            ("ShTripInfo", "value"): "row1Value",
        }
        # Properties the thresholds and units on bindings decide; they win
        # over whatever the inspector holds for the same key.
        derived, state_prop = self._derived_properties(widget, definition)
        known = definition.properties
        for key, value in widget.properties.items():
            if key in widget.bindings or key in derived:
                continue
            if value == "" and not self._blank_text(definition, key):
                continue
            # A key the registry does not declare (a hand-edited or
            # model-invented one) would be "Cannot assign to non-existent
            # property" on the panel; it is not emitted.
            if known and key not in known:
                continue
            # An enum value outside the declared choices is "unknown
            # enumeration" on the panel; the component's default is better.
            choices = definition.choices.get(key) if definition.choices else None
            if choices and value not in choices:
                continue
            qml_key = aliases.get((widget.type, key), key)
            # Property value is a sim.* tag name → emit osc() expression.
            if isinstance(value, str) and value in _SIM_TAGS:
                lines.append(f"{indent}    {qml_key}: {_sim_expression(value)}")
                continue
            if key == "source" and isinstance(value, str) and value.startswith("assets/"):
                value = "../" + value
            if (widget.type, key) in (("ShTabs", "tabs"), ("ShSelect", "options")):
                value = [part.strip() for part in str(value).split(",") if part.strip()]
                if not value:
                    continue
            # A project file may carry a size below its floor (a 0 px font
            # is invisible and warns on every repaint); it is raised here.
            value = clamp_property(key, value, widget.type)
            lines.append(f"{indent}    {qml_key}: {_literal(value)}")
        for key, value in derived.items():
            lines.append(f"{indent}    {key}: {value}")
        # A state control that both reads its state from a tag and writes it
        # back on interaction needs the read side as a Binding element: a
        # plain ``checked: Bus.value(...)`` is a property binding, and the
        # control's own ``checked = !checked`` on the first tap would
        # overwrite it for good. ``Binding on`` re-applies the tag value
        # whenever it changes and survives the assignment in between.
        two_way = {state_prop} if state_prop and state_prop in widget.bindings and any(
            action.kind == "write" and action.tag == widget.bindings[state_prop].tag
            for action in widget.actions.values()) else set()
        declared = (set(definition.properties) | set(definition.bindable_properties)) if definition else set()
        for key, binding in widget.bindings.items():
            qml_key = aliases.get((widget.type, key), key)
            # A binding on a property the component does not have is
            # "Cannot assign to non-existent property" and the whole file
            # fails to load -- an AI design binding ShAnnunciator "value"
            # left the Live Preview empty. Its thresholds still decide lit
            # and severity through ``derived`` above; only the raw
            # assignment goes. (ShTripInfo "value" becomes a Binding element
            # below, which cannot break the load.)
            if (declared and key not in declared and (widget.type, key) not in aliases
                    and not (widget.type == "ShTripInfo" and key == "value")):
                continue
            if key in derived:
                # The threshold expression already decides this property
                # (an annunciator's ``lit`` bound with a threshold, say).
                continue
            if (widget.type, key) in SERIES_PROPERTIES:
                expression = self._series_expression(widget, key, binding)
            elif binding.tag in _SIM_TAGS:
                expression = _sim_expression(binding.tag)
            else:
                # A text property (a gear letter, a caption) bound before its
                # tag arrives must read "", not 0. ``value`` stays numeric even
                # where it is typed str (ShValueTile formats a number), as does
                # anything scaled or formatted.
                if key in two_way:
                    fallback = _state_fallback(key)
                elif (definition.properties.get(key) is str and key != "value"
                      and binding.multiplier == 1.0 and not binding.offset and not binding.format):
                    fallback = '""'
                else:
                    fallback = "0"
                expression = self._value_expression(
                    binding, fallback, text_property=definition.properties.get(key) is str)
            # ShTripInfo needs string values for row1Value/row2Value; a raw
            # Bus.value() number would produce "52.31000000000001" which is
            # unreadable.  Format it with toFixed() so the trip box shows
            # something like "52.3".
            if widget.type == "ShTripInfo" and key in ("value",):
                numeric = self._numeric_expression(binding)
                expression = f'String(Number({numeric}).toFixed(1))'
                lines.append(f"{indent}    Binding {{ target: {widget.id}; property: \"{qml_key}\"; value: {expression} }}")
                continue
            if key in two_way:
                lines.append(f"{indent}    Binding on {qml_key} {{ value: {expression} }}")
            else:
                lines.append(f"{indent}    {qml_key}: {expression}")
        for signal, action in widget.actions.items():
            steps = [self._action_expression(widget, definition, signal, a) for a in action.all()]
            body = steps[0] if len(steps) == 1 else "{ " + "; ".join(steps) + " }"   # 13.1 list
            lines.append(f"{indent}    {_handler(signal)}: {body}")
        for child in widget.children:
            lines.extend(self._widget(child, depth + 1, widget.type))
        lines.append(f"{indent}}}")
        return lines

    @staticmethod
    def _numeric_expression(binding) -> str:
        """The bound reading in display units: tag value, scaled and offset."""
        expression = f'Bus.value({_literal(binding.tag)}, 0)'
        if binding.multiplier != 1.0:
            expression = f"({expression} * {binding.multiplier})"
        if binding.offset:
            expression = f"({expression} + {binding.offset})"
        return expression

    def _value_expression(self, binding, fallback: str = "0", text_property: bool = False) -> str:
        expression = self._numeric_expression(binding)
        if fallback != "0":
            expression = expression.replace(", 0)", f", {fallback})", 1)
        # Native bind.c formats the scaled number before substituting %1.
        # Keep trailing zeros and suppress floating-point noise in QML too,
        # without turning numeric gauge/input properties into strings.
        if binding.decimals >= 0 and (binding.format or text_property):
            expression = f"Number({expression}).toFixed({min(binding.decimals, 6)})"
        if binding.format:
            expression = f'{_literal(binding.format)}.arg({expression})'
        return expression

    @staticmethod
    def _series_expression(widget, key: str, binding) -> str:
        """Bus.history() / Bus.activeAlarms for list-valued properties.

        ``historyVersion`` is read first so the binding re-evaluates on every
        telemetry frame; a slot call alone would run once and never again.
        """
        if widget.type == "ShAlarmTable":
            return "Bus.activeAlarms"
        points = widget.properties.get("maxPoints", 100)
        return f"(Bus.historyVersion, Bus.history({_literal(binding.tag)}, {int(points)}))"

    #: Words a widget prints. Blank, they are blank on purpose: a reading
    #: laid over a drawing that prints its label has label "", and left out
    #: of the QML it fell back to the kit's "Value" (the panel drew none).
    _WORDS = ("label", "title", "caption", "subtitle", "unit", "units", "text")

    @classmethod
    def _blank_text(cls, definition, key) -> bool:
        """True when "" for `key` is to be written out: a word property
        whose kit default is not empty. Colours, enums and the rest keep
        their defaults when blank."""
        if definition is None or key not in cls._WORDS:
            return False
        if definition.properties.get(key) is not str or key in (definition.color_properties or ()):
            return False
        if definition.choices and key in definition.choices:
            return False
        default = (definition.defaults or {}).get(key)
        return isinstance(default, str) and default != ""

    def _derived_properties(self, widget, definition):
        """Properties decided by the bindings' thresholds and units.

        Returns ``(derived, state_property)`` where ``derived`` maps a QML
        property to the expression to emit and ``state_property`` is the
        control's own state property from the registry (or "").
        """
        derived: dict[str, str] = {}
        state_prop = getattr(definition, "state_property", "") or ""
        for key, binding in widget.bindings.items():
            if not binding.tag or binding.tag in _SIM_TAGS or (widget.type, key) in SERIES_PROPERTIES:
                continue
            if binding.unit:
                for unit_key in ("unit", "units"):
                    if unit_key in definition.properties and unit_key not in widget.bindings:
                        derived[unit_key] = _literal(binding.unit)
                        break
            warning = parse_threshold(binding.warning)
            critical = parse_threshold(binding.critical)
            if not (warning or critical):
                continue
            numeric = self._numeric_expression(binding)
            if widget.type in STATE_PROPERTIES:
                prop, (normal, warn, crit) = STATE_PROPERTIES[widget.type]
                expression = _literal(normal)
                if warning:
                    expression = f"({numeric} {warning[0]} {warning[1]}) ? {_literal(warn)} : {expression}"
                if critical:
                    expression = f"({numeric} {critical[0]} {critical[1]}) ? {_literal(crit)} : {expression}"
                derived[prop] = expression
                if widget.type == "ShAnnunciator":
                    trips = " || ".join(f"({numeric} {t[0]} {t[1]})" for t in (critical, warning) if t)
                    derived["lit"] = trips
            marks = THRESHOLD_PROPERTIES.get(widget.type, {})
            for severity, threshold in (("warning", warning), ("critical", critical)):
                if threshold and threshold[0] in marks.get(severity, {}):
                    derived[marks[severity][threshold[0]]] = _literal(threshold[1])
        return derived, state_prop

    @staticmethod
    def _action_expression(widget, definition, signal: str, action) -> str:
        """The handler body for one action on one signal."""
        if action.kind == "navigate":
            return f"root.navigateRequested({_literal(action.page)})"
        if action.kind in ("back", "shelve"):
            return "void 0"                     # panel-only (CONTRACT 13.1)
        if action.kind == "ack":
            return f"Bus.acknowledge({_literal(action.tag)})" if action.tag and action.tag != "*" \
                else ("Bus.acknowledge(alarm.tag)" if signal == "alarmActivated" else "void 0")
        if action.kind == "toggle":
            return f"Bus.write({_literal(action.tag)}, !Bus.value({_literal(action.tag)}, false))"
        if action.kind in ("increment", "decrement"):
            sign = "+" if action.kind == "increment" else "-"
            value = f"Bus.value({_literal(action.tag)}, 0) {sign} {float(action.step)!r}"
            if action.min is not None:
                value = f"Math.max({float(action.min)!r}, {value})"
            if action.max is not None:
                value = f"Math.min({float(action.max)!r}, {value})"
            return f"Bus.write({_literal(action.tag)}, {value})"
        if signal == "alarmActivated":
            # The table hands the alarm it was tapped on; any action here
            # means "acknowledge it".
            return "Bus.acknowledge(alarm.tag)"
        tag = _literal(action.tag)
        if action.kind == "pulse":
            return f"Bus.pulse({tag}, {int(action.ms)})"
        if action.value is not None:
            return f"Bus.write({tag}, {_literal(action.value)})"
        state = getattr(definition, "state_property", "") or ""
        if signal == "activated" and widget.type == "ShSelect":
            state = "index"        # the signal's own argument: the chosen row
        return f"Bus.write({tag}, {state or 'true'})"
