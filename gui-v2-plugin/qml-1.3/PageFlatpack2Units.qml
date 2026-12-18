import QtQuick
import Victron.VenusOS

/*
	Eltek Flatpack2 rectifier units. One entry per slot with a serial number; a click opens the
	unit's detail page. 16 is the driver's hard limit on units (MAX_UNITS_LIMIT).
*/
DeviceListPluginPage {
	id: root

	title: "Flatpack2 units"

	// 1.4 plugin pages get serviceUid; 1.3 passes the Device.
	readonly property string serviceUid: device.serviceUid

	// Other alternators with the same product id (0xB091) get an empty list.
	readonly property VeQuickItem processName: VeQuickItem { uid: root.serviceUid + "/Mgmt/ProcessName" }
	readonly property bool ours: processName.valid && processName.value === "dbus-eltek-flatpack2"

	GradientListView {
		model: root.ours ? 16 : 0

		header: PrimaryListLabel {
			text: "Rectifier units reported by the driver."
		}

		delegate: ListNavigation {
			id: entry

			required property int index

			readonly property VeQuickItem serial: VeQuickItem { uid: root.serviceUid + "/Units/" + entry.index + "/Serial" }
			readonly property VeQuickItem unitId: VeQuickItem { uid: root.serviceUid + "/Units/" + entry.index + "/Id" }
			readonly property VeQuickItem online: VeQuickItem { uid: root.serviceUid + "/Units/" + entry.index + "/Online" }
			readonly property VeQuickItem parked: VeQuickItem { uid: root.serviceUid + "/Units/" + entry.index + "/Parked" }
			readonly property VeQuickItem current: VeQuickItem { uid: root.serviceUid + "/Units/" + entry.index + "/Current" }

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
			onClicked: Global.pageManager.pushPage(Qt.resolvedUrl("PageFlatpack2Unit.qml").toString(),
					{ deviceUid: root.serviceUid, unit: entry.index })
		}
	}
}
