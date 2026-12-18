import QtQuick
import Victron.VenusOS

/*
	Details of one Flatpack2 rectifier. Opened from PageFlatpack2Units.qml, which sets deviceUid
	(the service uid of the driver) and unit (the slot number, /Units/<unit>/...).
*/
Page {
	id: root

	property string deviceUid
	property int unit: 0
	readonly property string base: deviceUid + "/Units/" + unit

	readonly property VeQuickItem online: VeQuickItem { uid: root.base + "/Online" }
	readonly property VeQuickItem parked: VeQuickItem { uid: root.base + "/Parked" }
	readonly property VeQuickItem alarmText: VeQuickItem { uid: root.base + "/AlarmText" }

	function yesNo(item) {
		return item.valid ? (item.value === 1 ? CommonWords.yes : CommonWords.no) : "--"
	}

	title: "Unit " + (unit + 1)

	GradientListView {
		model: VisibleItemModel {
			ListText {
				text: "Id"
				dataItem.uid: root.base + "/Id"
			}

			ListText {
				text: CommonWords.serial_number
				dataItem.uid: root.base + "/Serial"
			}

			ListText {
				text: CommonWords.model_name
				dataItem.uid: root.base + "/Model"
			}

			ListText {
				text: "Part number"
				dataItem.uid: root.base + "/PartNumber"
			}

			ListText {
				text: "Online"
				secondaryText: root.yesNo(root.online)
			}

			ListText {
				text: "Parked"
				secondaryText: root.yesNo(root.parked)
			}

			ListQuantity {
				text: CommonWords.voltage
				unit: VenusOS.Units_Volt_DC
				decimals: 2
				dataItem.uid: root.base + "/Voltage"
			}

			ListQuantity {
				text: CommonWords.current_amps
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.base + "/Current"
			}

			ListQuantity {
				text: "Maximum current"
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.base + "/MaxCurrent"
			}

			ListQuantity {
				text: "AC input"
				unit: VenusOS.Units_Volt_AC
				decimals: 0
				dataItem.uid: root.base + "/AcVoltage"
			}

			ListTemperature {
				text: "Intake temperature"
				decimals: 0
				dataItem.uid: root.base + "/TempIntake"
			}

			ListTemperature {
				text: "Exhaust temperature"
				decimals: 0
				dataItem.uid: root.base + "/TempExhaust"
			}

			ListText {
				text: CommonWords.alarms
				secondaryText: root.alarmText.valid && root.alarmText.value !== "" ? String(root.alarmText.value) : CommonWords.no
			}
		}
	}
}
