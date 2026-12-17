import QtQuick
import Victron.GuiPlugins

/*
	Details of one Flatpack2 rectifier. Opened from PageFlatpack2Units.qml, which sets deviceUid
	(the service uid of the driver) and unit (the slot number, /Units/<unit>/...).
*/
PluginPage {
	id: root

	property string deviceUid
	property int unit: 0
	readonly property string base: deviceUid + "/Units/" + unit

	readonly property PluginDataItem online: PluginDataItem { uid: root.base + "/Online" }
	readonly property PluginDataItem parked: PluginDataItem { uid: root.base + "/Parked" }
	readonly property PluginDataItem parkConfirmed: PluginDataItem { uid: root.base + "/ParkConfirmed" }
	readonly property PluginDataItem alarmText: PluginDataItem { uid: root.base + "/AlarmText" }

	function yesNo(item) {
		return item.valid ? (item.value === 1 ? PluginWords.yes : PluginWords.no) : "--"
	}

	title: "Unit " + (unit + 1)

	PluginItemListView {
		PluginListText {
			text: "Id"
			dataItem.uid: root.base + "/Id"
		}

		PluginListText {
			text: PluginWords.serial_number
			dataItem.uid: root.base + "/Serial"
		}

		PluginListText {
			text: PluginWords.model_name
			dataItem.uid: root.base + "/Model"
		}

		PluginListText {
			text: "Part number"
			dataItem.uid: root.base + "/PartNumber"
		}

		PluginListText {
			text: "Online"
			secondaryText: root.yesNo(root.online)
		}

		PluginListText {
			text: "Parked"
			secondaryText: root.yesNo(root.parked)
		}

		PluginListText {
			text: "Park confirmed"
			secondaryText: root.yesNo(root.parkConfirmed)
		}

		PluginListQuantity {
			text: PluginWords.voltage
			unit: PluginUnit.Volt_DC
			decimals: 2
			dataItem.uid: root.base + "/Voltage"
		}

		PluginListQuantity {
			text: PluginWords.current_amps
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.base + "/Current"
		}

		PluginListQuantity {
			text: "Maximum current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.base + "/MaxCurrent"
		}

		PluginListQuantity {
			text: "AC input"
			unit: PluginUnit.Volt_AC
			decimals: 0
			dataItem.uid: root.base + "/AcVoltage"
		}

		PluginListTemperature {
			text: "Intake temperature"
			decimals: 0
			dataItem.uid: root.base + "/TempIntake"
		}

		PluginListTemperature {
			text: "Exhaust temperature"
			decimals: 0
			dataItem.uid: root.base + "/TempExhaust"
		}

		PluginListText {
			text: PluginWords.alarms
			secondaryText: root.alarmText.valid && root.alarmText.value !== "" ? String(root.alarmText.value) : PluginWords.no
		}
	}
}
