import QtQuick
import Victron.GuiPlugins

/*
	Eltek Flatpack2 rectifier units. One entry per slot with a serial number; a click opens the
	unit's detail page. 16 is the driver's hard limit on units (MAX_UNITS_LIMIT).
*/
PluginDevicePage {
	id: root

	title: "Flatpack2 units"

	// Other alternators with the same product id (0xB091) get an empty list.
	readonly property PluginDataItem processName: PluginDataItem { uid: root.serviceUid + "/Mgmt/ProcessName" }
	readonly property bool ours: processName.valid && processName.value === "dbus-eltek-flatpack2"

	PluginModelListView {
		model: root.ours ? 16 : 0

		header: PluginPrimaryListLabel {
			text: "Rectifier units reported by the driver."
		}

		delegate: PluginListNavigation {
			id: entry

			required property int index

			readonly property PluginDataItem serial: PluginDataItem { uid: root.serviceUid + "/Units/" + entry.index + "/Serial" }
			readonly property PluginDataItem unitId: PluginDataItem { uid: root.serviceUid + "/Units/" + entry.index + "/Id" }
			readonly property PluginDataItem online: PluginDataItem { uid: root.serviceUid + "/Units/" + entry.index + "/Online" }
			readonly property PluginDataItem parked: PluginDataItem { uid: root.serviceUid + "/Units/" + entry.index + "/Parked" }
			readonly property PluginDataItem current: PluginDataItem { uid: root.serviceUid + "/Units/" + entry.index + "/Current" }

			preferredVisible: serial.valid && serial.value !== ""
			text: "Unit " + (unitId.valid ? unitId.value : entry.index + 1)
			caption: serial.valid ? String(serial.value) : ""
			secondaryText: {
				if (!online.valid || online.value !== 1) {
					return "Offline"
				}
				if (parked.valid && parked.value === 1) {
					return "Parked"
				}
				return current.valid ? current.value.toFixed(1) + " A" : "--"
			}
			pageUrl: Qt.resolvedUrl("PageFlatpack2Unit.qml")
			pageProperties: ({ deviceUid: root.serviceUid, unit: entry.index })
		}
	}
}
