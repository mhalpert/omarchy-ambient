import QtQuick
import Quickshell.Io

// Keeps the Ambient daemon running for as long as the plugin is enabled.
// The daemon is a child of the shell: it starts with it, stops with it, and
// nothing is installed outside the plugin folder.
Item {
  id: service

  property var shell: null
  property var manifest: null

  readonly property string helper: String(Qt.resolvedUrl("ambientctl.py")).replace(/^file:\/\//, "")

  Process {
    id: daemon
    command: ["python3", decodeURIComponent(service.helper), "daemon"]
    running: true
    // It only exits by itself when it crashed or another copy holds the lock;
    // either way, try again shortly rather than spinning.
    onExited: restart.restart()
  }

  Timer {
    id: restart
    interval: 15000
    onTriggered: daemon.running = true
  }
}
