// Generated from .edsui; edit the source model, not this file.
import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import Shadcn 1.0

Rectangle {
    id: root
    width: 1024
    height: 768
    color: "#0a0f14"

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
    // ── Drive cycle (sim.car.*): one 60 s lap of a real drive ──────────────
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
    // ────────────────────────────────────────────────────────────────────────

    Text {
        id: titleText
        x: 420
        y: 10
        width: 180
        height: 24
        text: "TAKEOFF MODE"
        font.pixelSize: 12
        font.bold: true
        color: "#ffd400"
        horizontalAlignment: Text.AlignHCenter
    }

    ShAnnunciator {
        id: annFlaps
        x: 10
        y: 38
        width: 110
        height: 38
        text: "FLAPS"
        severity: "caution"
        lit: Math.round(osc(0.0, 1.0, 0.8))
    }

    ShAnnunciator {
        id: annGear
        x: 130
        y: 38
        width: 110
        height: 38
        text: "GEAR"
        severity: "warning"
        lit: Math.round(osc(0.0, 1.0, 0.5))
    }

    ShAnnunciator {
        id: annToga
        x: 250
        y: 38
        width: 110
        height: 38
        text: "TOGA"
        severity: "warning"
        lit: Math.round(osc(0.0, 1.0, 0.3))
    }

    ShAnnunciator {
        id: annSls
        x: 370
        y: 38
        width: 110
        height: 38
        text: "SLIDE"
        severity: "advisory"
        lit: Math.round(osc(0.0, 1.0, 2.0))
    }

    ShFlightDirector {
        id: flightDirector
        x: 360
        y: 130
        width: 180
        height: 120
        pitchLimit: 15.0
        rollLimit: 30.0
        pitchCommand: osc(-10.0, 10.0, 0.2)
        rollCommand: osc(-15.0, 15.0, 0.8)
        active: Math.round(osc(0.0, 1.0, 0.1))
        mode: osc(0.0, 1.0, 0.0)
    }

    ShTape {
        id: airspeedTape
        x: 130
        y: 100
        width: 80
        height: 260
        minimumValue: 0
        maximumValue: 250
        step: 10
        span: 60
        label: "IAS"
        units: "KTS"
        side: "left"
        value: osc(60.0, 200.0, 0.4)
    }

    ShTape {
        id: altitudeTape
        x: 745
        y: 100
        width: 80
        height: 260
        minimumValue: 0
        maximumValue: 10000
        step: 500
        span: 2000
        label: "ALT"
        units: "FT"
        side: "right"
        value: Math.round(osc_slow(1000.0, 5000.0, 0.3))
    }

    ShAttitude {
        id: attitudeIndicator
        x: 370
        y: 260
        width: 220
        height: 220
        pixelsPerDegree: 4
        pitch: osc(-20.0, 20.0, 0.0)
        roll: osc(-30.0, 30.0, 1.1)
    }

    ShCompass {
        id: headingIndicator
        x: 405
        y: 490
        width: 180
        height: 110
        course: -1
        heading: Math.round(osc_slow(0.0, 359.0, 0.6))
        headingBug: osc_slow(0.0, 359.0, 0.9)
    }

    ShVSI {
        id: verticalSpeed
        x: 660
        y: 280
        width: 72
        height: 220
        range: 2000
        units: "FPM"
        value: osc(-1500.0, 1500.0, 1.2)
    }

    ShTurnCoordinator {
        id: turnCoordinator
        x: 600
        y: 510
        width: 180
        height: 110
        standardRate: 3
        slipLimit: 1
        turnRate: osc_slow(-3.0, 3.0, 0.3)
        slip: osc(-1.0, 1.0, 1.7)
    }

    ShDataField {
        id: groundSpeedField
        x: 10
        y: 100
        width: 110
        height: 46
        label: "GROUND SPD"
        units: "KTS"
        severity: "advisory"
        stacked: true
        value: Math.round(osc(80.0, 180.0, 0.3))
    }

    ShDataField {
        id: baroField
        x: 10
        y: 160
        width: 110
        height: 46
        label: "BARO"
        units: "inHg"
        severity: "advisory"
        stacked: true
        value: Math.round(osc_slow(29.5, 30.5, 0.9))
    }

    ShDataField {
        id: oatField
        x: 10
        y: 220
        width: 110
        height: 46
        label: "OAT"
        units: "°C"
        severity: "advisory"
        stacked: true
        value: Math.round(osc_slow(-20.0, 40.0, 2.0))
    }

    ShDataField {
        id: windSpeedField
        x: 10
        y: 280
        width: 110
        height: 46
        label: "WIND"
        units: "KTS"
        severity: "advisory"
        stacked: true
        value: Math.round(osc(0.0, 50.0, 1.3))
    }

    ShDataField {
        id: climbRateField
        x: 10
        y: 340
        width: 110
        height: 46
        label: "CLIMB RATE"
        units: "FPM"
        severity: "advisory"
        stacked: true
        value: osc(-1500.0, 1500.0, 1.2)
    }

    ShNumDisplay {
        id: distanceField
        x: 870
        y: 100
        width: 140
        height: 48
        unit: "NM"
        label: "DISTANCE GND"
        normalColor: "#17c964"
        warningColor: "#f5a524"
        faultColor: "#f31260"
        value: Math.round(osc_slow(0.0, 100.0, 0.5))
    }

    ShNumDisplay {
        id: tasField
        x: 870
        y: 165
        width: 140
        height: 48
        unit: "KTS"
        label: "TRUE AIR SPD"
        normalColor: "#17c964"
        warningColor: "#f5a524"
        faultColor: "#f31260"
        value: Math.round(osc(80.0, 300.0, 0.45))
    }

    ShStatDot {
        id: gearStatusDot
        x: 870
        y: 350
        width: 36
        height: 36
        state: Math.round(osc(0.0, 1.0, 1.5))
    }

    Text {
        id: gearLabel
        x: 870
        y: 390
        width: 140
        height: 24
        text: "GEAR STATUS"
        font.pixelSize: 10
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignHCenter
    }

    Text {
        id: takeoffSpeedLabel
        x: 870
        y: 230
        width: 140
        height: 24
        text: "V2 = 155 KTS"
        font.pixelSize: 11
        font.bold: true
        color: "#ffd400"
        horizontalAlignment: Text.AlignHCenter
    }

    ShSegmentBar {
        id: fuelPercentBar
        x: 870
        y: 270
        width: 140
        height: 24
        minimumValue: 0
        maximumValue: 100
        label: "FUEL %"
        segments: 20
        value: Math.round(osc_slow(20.0, 95.0, 0.0))
    }

    ShNumDisplay {
        id: oatDisplay
        x: 870
        y: 310
        width: 140
        height: 48
        unit: "°C"
        label: "OAT @ ALT"
        normalColor: "#17c964"
        warningColor: "#f5a524"
        faultColor: "#f31260"
        value: Math.round(osc_slow(-60.0, -30.0, 0.5))
    }
}
