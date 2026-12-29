import QtQuick
import QtQuick.Layouts
import Quickshell.Services.Mpris
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "lumbre.player"

  readonly property var player: (Mpris.players?.values ?? []).find(
    player => player.dbusName === "org.mpris.MediaPlayer2.Lumbre") ?? null
  readonly property string bookTitle: player?.trackTitle?.slice(0, 256) ?? ""
  readonly property bool playing: player?.isPlaying ?? false
  readonly property bool canToggle: player?.canTogglePlaying ?? false
  readonly property int fragment: player?.metadata?.["lumbre:fragment"] ?? 0
  readonly property int totalFragments: player?.metadata?.["lumbre:fragments"] ?? 0
  readonly property real rawSpeed: player?.metadata?.["lumbre:speed"] ?? (player?.rate ?? 1.0)
  property real pendingSpeed: -1
  readonly property real speed: pendingSpeed > 0 ? pendingSpeed : rawSpeed
  readonly property var speedSteps: [0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
  property bool popupOpen: false

  onRawSpeedChanged: {
    if (pendingSpeed > 0 && Math.abs(rawSpeed - pendingSpeed) < 0.01) {
      pendingSpeed = -1
      pendingSpeedReset.stop()
    }
  }

  Timer {
    id: pendingSpeedReset
    interval: 1500
    repeat: false
    onTriggered: root.pendingSpeed = -1
  }

  function cycleSpeed() {
    if (!player) return
    let next = speedSteps[0]
    for (let i = 0; i < speedSteps.length; ++i) {
      if (speed < speedSteps[i] - 0.01) {
        next = speedSteps[i]
        break
      }
    }
    pendingSpeed = next
    pendingSpeedReset.restart()
    player.rate = next
  }

  function speedLabel() {
    const rounded = Math.round(speed * 100) / 100
    return rounded + "×"
  }

  visible: player !== null
  implicitWidth: visible ? controls.implicitWidth : 0
  implicitHeight: visible ? controls.implicitHeight : 0

  function close() { popupOpen = false }
  onPlayerChanged: if (!player) close()

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  GridLayout {
    id: controls
    columns: root.bar?.vertical ? 1 : 2
    rowSpacing: 0
    columnSpacing: 0

    WidgetButton {
      bar: root.bar
      text: root.playing ? "󰏤" : "󰐊"
      centerFigures: false
      interactive: root.canToggle
      tooltipText: {
        const action = strings.t(root.playing ? "pause" : "play")
        if (!root.bookTitle) return action
        if (root.totalFragments > 0)
          return action + " · " + root.bookTitle + " (" + root.fragment + "/" + root.totalFragments + ")"
        return action + " · " + root.bookTitle
      }
      Accessible.role: Accessible.Button
      Accessible.name: tooltipText
      onPressed: function(button) {
        if (button === Qt.RightButton) root.popupOpen = !root.popupOpen
        else if (button === Qt.LeftButton && root.canToggle) root.player.togglePlaying()
      }
    }

    WidgetButton {
      bar: root.bar
      text: "󰅀"
      centerFigures: false
      tooltipText: strings.t("panel")
      Accessible.role: Accessible.Button
      Accessible.name: tooltipText
      onPressed: function(button) {
        if (button === Qt.LeftButton || button === Qt.RightButton)
          root.popupOpen = !root.popupOpen
      }
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen && root.player !== null
    contentWidth: popup.fittedContentWidth(Style.space(300))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(8)
      focus: popup.open
      Keys.onEscapePressed: root.close()

      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: root.bookTitle || "Lumbre"
        elide: Text.ElideRight
        color: Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.subtitle
        font.bold: true
      }

      Text {
        visible: root.totalFragments > 0
        textFormat: Text.PlainText
        text: strings.t("progress").arg(Commons.I18n.formatNumber(root.fragment))
                                   .arg(Commons.I18n.formatNumber(root.totalFragments))
        color: Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.body
      }

      Item {
        width: parent.width
        height: 4
        visible: root.totalFragments > 0

        Rectangle {
          anchors.fill: parent
          radius: height / 2
          color: Commons.Color.popups.text
          opacity: 0.18
        }

        Rectangle {
          anchors.left: parent.left
          width: parent.width * (root.totalFragments > 0 ? Math.min(1, Math.max(0, root.fragment / root.totalFragments)) : 0)
          height: parent.height
          radius: height / 2
          color: Commons.Color.accent
        }
      }

      Row {
        spacing: Style.space(6)
        anchors.horizontalCenter: parent.horizontalCenter
        LayoutMirroring.enabled: false

        Button {
          iconText: "󰒮"
          foreground: Commons.Color.popups.text
          Accessible.name: strings.t("previous")
          enabled: root.player?.canGoPrevious ?? false
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.player.previous()
        }
        Button {
          iconText: root.playing ? "󰏤" : "󰐊"
          foreground: Commons.Color.popups.text
          Accessible.name: strings.t(root.playing ? "pause" : "play")
          enabled: root.canToggle
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.player.togglePlaying()
        }
        Button {
          iconText: "󰒭"
          foreground: Commons.Color.popups.text
          Accessible.name: strings.t("next")
          enabled: root.player?.canGoNext ?? false
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.player.next()
        }
      }

      Button {
        width: parent.width
        text: strings.t("speed").arg(root.speedLabel())
        foreground: Commons.Color.popups.text
        Accessible.name: strings.t("speed").arg(root.speedLabel())
        enabled: root.player !== null
        opacity: enabled ? 1.0 : 0.45
        onClicked: root.cycleSpeed()
      }

      Button {
        width: parent.width
        text: strings.t("return")
        foreground: Commons.Color.popups.text
        enabled: root.player?.canRaise ?? false
        opacity: enabled ? 1.0 : 0.45
        onClicked: {
          root.player.raise()
          root.close()
        }
      }
    }
  }
}
