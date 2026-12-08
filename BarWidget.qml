import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "io.github.mhalpert.ambient"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  property bool popupOpen: false

  // Live state, from `ambientctl.py status`.
  property bool loaded: false
  property bool daemonRunning: false
  property string brightnessState: "off"
  property string cameraDevice: ""
  property real luma: -1
  property int targetBrightness: -1
  property int currentBrightness: -1
  property real holdUntil: 0
  property int manualHoldMin: 30
  property string themeError: ""
  property string themeBasis: "hours"
  property string themeWanted: ""
  property string sunLocation: ""
  property string sunrise: ""
  property string sunset: ""

  // Settings.
  property bool autoBrightness: false
  property bool themeSchedule: false
  property string themeMode: "auto"
  property int sampleIntervalSec: 30
  property int minBrightness: 10
  property int maxBrightness: 100
  property string lightTheme: ""
  property string darkTheme: ""
  property int lightHour: 7
  property int darkHour: 19

  property var themes: []
  property var pendingPatch: null

  readonly property string helper: decodeURIComponent(String(Qt.resolvedUrl("ambientctl.py")).replace(/^file:\/\//, ""))

  function close() { popupOpen = false }

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  function num(value, fallback) {
    var n = Number(value)
    return value === null || value === undefined || isNaN(n) ? fallback : n
  }

  function refreshStatus() {
    if (!statusProc.running) statusProc.running = true
  }

  // Changes made while one is being written are merged and sent after it.
  function applySetting(patch) {
    var merged = pendingPatch || {}
    for (var key in patch) merged[key] = patch[key]
    pendingPatch = merged
    flushSettings()
  }

  function flushSettings() {
    if (setProc.running || !pendingPatch) return
    setProc.command = ["python3", root.helper, "set", "--json", JSON.stringify(pendingPatch)]
    pendingPatch = null
    setProc.running = true
  }

  function poke(args) {
    if (pokeProc.running) return
    pokeProc.command = ["python3", root.helper, "poke"].concat(args)
    pokeProc.running = true
  }

  function setBrightness(percent) {
    brightnessProc.command = ["python3", root.helper, "brightness", String(percent)]
    brightnessProc.running = true
  }

  function syncFromStatus(obj) {
    if (!obj || typeof obj !== "object") return
    var s = obj.settings || {}
    var rt = obj.runtime || {}
    var theme = obj.theme || {}
    autoBrightness = s.auto_brightness === true
    themeSchedule = s.theme_schedule === true
    themeMode = s.theme_mode === "manual" ? "manual" : "auto"
    sampleIntervalSec = num(s.sample_interval_sec, 30)
    minBrightness = num(s.min_brightness, 10)
    maxBrightness = num(s.max_brightness, 100)
    manualHoldMin = num(s.manual_hold_min, 30)
    holdUntil = num(rt.hold_until, 0)
    lightTheme = String(s.light_theme || "")
    darkTheme = String(s.dark_theme || "")
    lightHour = num(s.light_hour, 7)
    darkHour = num(s.dark_hour, 19)

    daemonRunning = obj.daemon_running === true
    brightnessState = String(rt.brightness_state || "off")
    cameraDevice = String(obj.camera || "")
    luma = num(rt.luma_smoothed, num(rt.luma, -1))
    targetBrightness = num(rt.target, -1)
    currentBrightness = num(obj.brightness, -1)
    themeError = String(rt.theme_error || "")
    themeBasis = String(theme.basis || "hours")
    themeWanted = String(theme.theme || "")
    sunLocation = String(theme.location || "")
    sunrise = String(theme.sunrise || "")
    sunset = String(theme.sunset || "")
    loaded = true
  }

  readonly property string statusText: {
    if (!loaded) return ""
    if (!daemonRunning) return strings.t("status.daemon_stopped")
    if (currentBrightness < 0) return strings.t("status.no_backlight")
    if (!autoBrightness) return strings.t("status.off")
    if (brightnessState === "manual_hold" && holdUntil > 0)
      return strings.t("status.manual_hold").arg(new Date(holdUntil * 1000).toLocaleTimeString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat))
    if (brightnessState === "no_camera") return strings.t("status.no_camera")
    if (brightnessState === "camera_busy") return strings.t("status.camera_busy")
    if (brightnessState === "camera_error") return strings.t("status.camera_error")
    if (brightnessState === "set_failed") return strings.t("status.set_failed")
    if (brightnessState === "no_backlight") return strings.t("status.no_backlight")
    return strings.t("status.watching").arg(cameraDevice)
  }
  readonly property bool statusIsProblem: loaded && (!daemonRunning || currentBrightness < 0
    || (autoBrightness && ["no_camera", "camera_error", "set_failed", "no_backlight"].indexOf(brightnessState) >= 0))

  function cycleTheme(which, dir) {
    var list = root.themes
    if (!list || list.length === 0) {
      if (!themesProc.running) themesProc.running = true
      return
    }
    var current = String(which === "light" ? lightTheme : darkTheme).toLowerCase()
    var idx = 0
    for (var i = 0; i < list.length; i++) {
      if (String(list[i]).toLowerCase() === current) { idx = i; break }
    }
    var next = String(list[(idx + dir + list.length) % list.length])
    if (which === "light") { root.lightTheme = next; applySetting({ light_theme: next }) }
    else { root.darkTheme = next; applySetting({ dark_theme: next }) }
  }

  function hourLabel(hour) {
    return (hour < 10 ? "0" : "") + hour + ":00"
  }

  Process {
    id: statusProc
    command: ["python3", root.helper, "status"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try { root.syncFromStatus(JSON.parse(text)) } catch (e) { console.warn("ambient: unreadable status") }
      }
    }
  }

  Process {
    id: setProc
    // Every bar's copy of the widget shows the new setting, not just this one.
    onExited: {
      root.flushSettings()
      if (!running) root.broadcast("refreshStatus")
    }
  }

  Process {
    id: brightnessProc
    onExited: pokeFollowUp.restart()
  }

  Process {
    id: pokeProc
    onExited: pokeFollowUp.restart()
  }

  // A sample takes the camera a second or two; read the result once it is in.
  Timer {
    id: pokeFollowUp
    interval: 2500
    onTriggered: root.refreshStatus()
  }

  Process {
    id: themesProc
    command: ["omarchy", "theme", "list"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var lines = String(text).split("\n").map(function(s) { return s.trim().slice(0, 128) })
          .filter(function(s) { return s.length > 0 }).slice(0, 500)
        if (lines.length > 0) root.themes = lines
      }
    }
  }

  // Only poll while the card is showing; closed, the widget does nothing.
  Timer {
    interval: 3000
    running: root.popupOpen
    repeat: true
    onTriggered: root.refreshStatus()
  }

  Component.onCompleted: refreshStatus()

  onPopupOpenChanged: {
    if (!popupOpen) return
    refreshStatus()
    if (!themesProc.running) themesProc.running = true
  }

  component Label: Text {
    textFormat: Text.PlainText
    color: Commons.Color.popups.text
    font.family: Style.font.family
    font.pixelSize: Style.font.bodySmall
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.autoBrightness ? "󰃠" : "󰃞"
    active: root.statusIsProblem && root.autoBrightness
    tooltipText: strings.t("tooltip")
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) root.applySetting({ auto_brightness: !root.autoBrightness })
      else root.popupOpen = !root.popupOpen
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(360))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Flickable {
      anchors.fill: parent
      contentWidth: width
      contentHeight: column.implicitHeight
      clip: true
      boundsBehavior: Flickable.StopAtBounds

      Column {
        id: column
        width: parent.width
        spacing: Style.space(10)

        // --- Brightness ---
        RowLayout {
          width: parent.width
          spacing: Style.space(8)
          Label {
            Layout.fillWidth: true
            text: strings.t("auto_brightness")
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          Button {
            text: root.autoBrightness ? strings.t("on") : strings.t("off")
            selected: root.autoBrightness
            bordered: true
            onClicked: root.applySetting({ auto_brightness: !root.autoBrightness })
          }
        }

        Label {
          width: parent.width
          visible: text !== ""
          text: root.statusText
          color: root.statusIsProblem ? Commons.Color.urgent : Commons.Color.popups.text
          opacity: root.statusIsProblem ? 1 : 0.7
          wrapMode: Text.Wrap
        }

        Column {
          width: parent.width
          spacing: Style.space(2)
          visible: root.currentBrightness >= 0
          RowLayout {
            width: parent.width
            Label { Layout.fillWidth: true; text: strings.t("brightness_now") }
            Label { text: strings.t("percent").arg(Commons.I18n.formatNumber(brightnessSlider.shown)) }
          }
          PanelSlider {
            id: brightnessSlider
            property int shown: Math.round(dragging ? liveValue : value)
            width: parent.width
            bar: root.bar
            minimum: 1; maximum: 100; step: 1; integer: true
            value: root.currentBrightness >= 0 ? root.currentBrightness : 50
            onReleased: function(v) {
              root.currentBrightness = Math.round(v)
              root.setBrightness(Math.round(v))
            }
          }
        }

        Column {
          width: parent.width
          spacing: Style.space(6)
          RowLayout {
            width: parent.width
            Label { Layout.fillWidth: true; text: strings.t("ambient_light") }
            Label {
              opacity: 0.8
              text: root.luma < 0 ? strings.t("no_reading")
                : root.targetBrightness < 0 ? Commons.I18n.formatNumber(Math.round(root.luma))
                : strings.t("light_to_target").arg(Commons.I18n.formatNumber(Math.round(root.luma))).arg(Commons.I18n.formatNumber(root.targetBrightness))
            }
          }
          // What the camera sees, 0-255. A meter, not a control.
          Rectangle {
            width: parent.width
            height: Math.max(4, Style.space(4))
            radius: height / 2
            color: Qt.alpha(Commons.Color.popups.text, 0.15)
            Rectangle {
              height: parent.height
              radius: parent.radius
              color: Commons.Color.popups.text
              width: parent.width * Math.max(0, Math.min(1, root.luma / 255))
              Behavior on width { NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic } }
            }
          }
        }

        Button {
          text: strings.t("sample_now")
          bordered: true
          onClicked: root.poke([])
        }

        Repeater {
          model: [
            { label: "min_brightness", key: "min_brightness", unit: "percent", min: 1, max: 100, step: 1, prop: "minBrightness" },
            { label: "max_brightness", key: "max_brightness", unit: "percent", min: 1, max: 100, step: 1, prop: "maxBrightness" },
            { label: "interval", key: "sample_interval_sec", unit: "seconds", min: 10, max: 300, step: 10, prop: "sampleIntervalSec" },
            { label: "manual_hold", key: "manual_hold_min", unit: "minutes", min: 0, max: 120, step: 5, prop: "manualHoldMin" }
          ]
          RowLayout {
            id: row
            required property var modelData
            width: column.width
            spacing: Style.space(6)
            Label { Layout.preferredWidth: Style.space(110); text: strings.t(row.modelData.label); elide: Text.ElideRight }
            PanelSlider {
              id: slider
              Layout.fillWidth: true
              bar: root.bar
              minimum: row.modelData.min; maximum: row.modelData.max; step: row.modelData.step; integer: true
              value: root[row.modelData.prop]
              onReleased: function(v) {
                var snapped = Math.round(v / row.modelData.step) * row.modelData.step
                var patch = {}
                patch[row.modelData.key] = Math.max(row.modelData.min, Math.min(row.modelData.max, snapped))
                root[row.modelData.prop] = patch[row.modelData.key]
                root.applySetting(patch)
              }
            }
            Label {
              Layout.preferredWidth: Style.space(52)
              horizontalAlignment: Text.AlignRight
              text: {
                var shown = Math.round(slider.dragging ? slider.liveValue : slider.value)
                return row.modelData.key === "manual_hold_min" && shown === 0 ? strings.t("never")
                  : strings.t(row.modelData.unit).arg(Commons.I18n.formatNumber(shown))
              }
            }
          }
        }

        PanelSeparator { width: parent.width }

        // --- Theme schedule ---
        RowLayout {
          width: parent.width
          spacing: Style.space(8)
          Label {
            Layout.fillWidth: true
            text: strings.t("theme_schedule")
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          Button {
            text: root.themeSchedule ? strings.t("on") : strings.t("off")
            selected: root.themeSchedule
            bordered: true
            onClicked: root.applySetting({ theme_schedule: !root.themeSchedule })
          }
        }

        RowLayout {
          width: parent.width
          spacing: Style.space(6)
          Label { Layout.fillWidth: true; text: strings.t("mode") }
          Button {
            text: strings.t("mode_auto")
            selected: root.themeMode === "auto"
            bordered: true
            onClicked: root.applySetting({ theme_mode: "auto" })
          }
          Button {
            text: strings.t("mode_manual")
            selected: root.themeMode === "manual"
            bordered: true
            onClicked: root.applySetting({ theme_mode: "manual" })
          }
        }

        Label {
          width: parent.width
          visible: root.themeMode === "auto"
          opacity: 0.75
          wrapMode: Text.Wrap
          text: {
            if (root.themeBasis !== "sun") return strings.t("sun_unknown")
            if (root.sunrise === "" || root.sunset === "") return strings.t("sun_none")
            return root.sunLocation !== ""
              ? strings.t("sun_times_at").arg(root.sunrise).arg(root.sunset).arg(root.sunLocation)
              : strings.t("sun_times").arg(root.sunrise).arg(root.sunset)
          }
        }

        Repeater {
          model: ["light", "dark"]
          RowLayout {
            id: themeRow
            required property string modelData
            width: column.width
            spacing: Style.space(6)
            Label { Layout.preferredWidth: Style.space(84); text: strings.t(themeRow.modelData + "_theme") }
            Button { text: Commons.I18n.rightToLeft ? "›" : "‹"; bordered: true; onClicked: root.cycleTheme(themeRow.modelData, -1) }
            Label {
              Layout.fillWidth: true
              text: themeRow.modelData === "light" ? root.lightTheme : root.darkTheme
              elide: Text.ElideRight
              horizontalAlignment: Text.AlignHCenter
            }
            Button { text: Commons.I18n.rightToLeft ? "‹" : "›"; bordered: true; onClicked: root.cycleTheme(themeRow.modelData, 1) }
          }
        }

        Repeater {
          model: root.themeMode === "manual" ? [
            { label: "light_hour", key: "light_hour", prop: "lightHour" },
            { label: "dark_hour", key: "dark_hour", prop: "darkHour" }
          ] : []
          RowLayout {
            id: hourRow
            required property var modelData
            width: column.width
            spacing: Style.space(6)
            Label { Layout.preferredWidth: Style.space(110); text: strings.t(hourRow.modelData.label); elide: Text.ElideRight }
            PanelSlider {
              id: hourSlider
              Layout.fillWidth: true
              bar: root.bar
              minimum: 0; maximum: 23; step: 1; integer: true
              value: root[hourRow.modelData.prop]
              onReleased: function(v) {
                var patch = {}
                patch[hourRow.modelData.key] = Math.round(v)
                root[hourRow.modelData.prop] = Math.round(v)
                root.applySetting(patch)
              }
            }
            Label {
              Layout.preferredWidth: Style.space(44)
              horizontalAlignment: Text.AlignRight
              text: root.hourLabel(Math.round(hourSlider.dragging ? hourSlider.liveValue : hourSlider.value))
            }
          }
        }

        RowLayout {
          width: parent.width
          spacing: Style.space(8)
          Button {
            text: strings.t("apply_theme_now")
            bordered: true
            onClicked: root.poke(["--theme"])
          }
          Label {
            Layout.fillWidth: true
            elide: Text.ElideRight
            opacity: root.themeError !== "" ? 1 : 0.7
            color: root.themeError !== "" ? Commons.Color.urgent : Commons.Color.popups.text
            text: root.themeError !== "" ? root.themeError
              : root.themeWanted !== "" ? strings.t("theme_now").arg(root.themeWanted) : ""
          }
        }
      }
    }
  }
}
