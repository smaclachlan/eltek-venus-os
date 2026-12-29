import QtQuick
import Victron.VenusOS

/*
	One slot of the driver's own charge schedule, /Settings/Schedule/<slot>/... Opened from
	PageFlatpack2Schedule.qml, which sets deviceUid (the service uid of the driver) and slot (0..4).

	Each value is written as soon as it is changed, so a half-edited slot can take effect. Day is
	therefore set last, and the slot is disabled while it is edited.

	Start and Duration are whole seconds, which the driver requires as integers; ListTimeSelector
	writes them as such.
*/
Page {
	id: root

	property string deviceUid
	property int slot: 0
	readonly property string base: deviceUid + "/Settings/Schedule/" + slot

	title: "Slot " + (slot + 1)

	GradientListView {
		model: VisibleItemModel {
			PrimaryListLabel {
				text: "Each value applies as soon as it is changed. Set Day to Disabled first, change the other values, then set Day last."
			}

			ListRadioButtonGroup {
				text: "Day"
				dataItem.uid: root.base + "/Day"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "Disabled", value: -1 },
					{ display: "Every day", value: 7 },
					{ display: "Weekdays", value: 8 },
					{ display: "Weekends", value: 9 },
					{ display: "Sunday", value: 0 },
					{ display: "Monday", value: 1 },
					{ display: "Tuesday", value: 2 },
					{ display: "Wednesday", value: 3 },
					{ display: "Thursday", value: 4 },
					{ display: "Friday", value: 5 },
					{ display: "Saturday", value: 6 },
					{ display: "Monthly (on the 1st)", value: 11 }
				]
			}

			ListTimeSelector {
				text: "Start time (hh:mm)"
				dataItem.uid: root.base + "/Start"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			// 24:00 is the longest the driver takes: a longer value is refused.
			ListTimeSelector {
				text: "Duration (hh:mm)"
				caption: "At most 24:00"
				dataItem.uid: root.base + "/Duration"
				maximumHour: 24
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			ListSpinBox {
				text: "Target SOC"
				caption: "100 = charge for the whole slot"
				suffix: " %"
				from: 0
				to: 100
				dataItem.uid: root.base + "/Soc"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}
		}
	}
}
