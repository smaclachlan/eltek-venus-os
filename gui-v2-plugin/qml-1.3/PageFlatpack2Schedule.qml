import QtQuick
import Victron.VenusOS

/*
	The driver's own charge schedule: the minimum SOC and five slots. Opened from
	PageFlatpack2Overview.qml, which sets deviceUid (the service uid of the driver). The driver
	follows it when /Settings/Schedule/Source is Internal, or Automatic without ESS. A click on a
	slot opens PageFlatpack2ScheduleSlot.qml.
*/
Page {
	id: root

	property string deviceUid

	title: "Internal schedule"

	// One entry per slot, /Settings/Schedule/<slot>/... The summary copes with values that are
	// missing or out of range (the driver keeps whatever was stored): it never throws.
	component SlotEntry: ListNavigation {
		id: entry

		// Inline components do not share the scope of the file: the page's id is not visible here.
		required property string deviceUid
		required property int slot

		readonly property VeQuickItem day: VeQuickItem { uid: entry.deviceUid + "/Settings/Schedule/" + entry.slot + "/Day" }
		readonly property VeQuickItem start: VeQuickItem { uid: entry.deviceUid + "/Settings/Schedule/" + entry.slot + "/Start" }
		readonly property VeQuickItem duration: VeQuickItem { uid: entry.deviceUid + "/Settings/Schedule/" + entry.slot + "/Duration" }
		readonly property VeQuickItem soc: VeQuickItem { uid: entry.deviceUid + "/Settings/Schedule/" + entry.slot + "/Soc" }

		function isNumber(item) {
			return item.valid && typeof item.value === "number" && isFinite(item.value)
		}

		// 0 is Sunday; 7 every day, 8 weekdays, 9 weekends, 11 the 1st of the month; negative is disabled.
		function dayText() {
			if (!isNumber(day)) {
				return "--"
			}
			const names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
			if (day.value >= 0 && day.value <= 6) {
				return "Every " + names[Math.floor(day.value)]
			}
			switch (day.value) {
			case 7: return "Every day"
			case 8: return "Weekdays"
			case 9: return "Weekends"
			case 11: return "Monthly (1st)"
			default: return "Unknown day"
			}
		}

		function startText() {
			if (!isNumber(start) || start.value < 0 || start.value >= 86400) {
				return "--:--"
			}
			const minutes = Math.floor(start.value / 60)
			const hh = Math.floor(minutes / 60)
			const mm = minutes % 60
			return (hh < 10 ? "0" : "") + hh + ":" + (mm < 10 ? "0" : "") + mm
		}

		function durationText() {
			if (!isNumber(duration) || duration.value < 0 || duration.value > 86400) {
				return "--"
			}
			const minutes = Math.round(duration.value / 60)
			const hours = Math.floor(minutes / 60)
			const rest = minutes % 60
			if (hours === 0) {
				return rest + " min"
			}
			return hours + " h" + (rest === 0 ? "" : " " + rest + " min")
		}

		function socText() {
			if (!isNumber(soc) || soc.value < 0 || soc.value > 100) {
				return "--"
			}
			return "to " + Math.round(soc.value) + "%"
		}

		function summary() {
			if (isNumber(day) && day.value < 0) {
				return "Disabled"
			}
			return dayText() + " " + startText() + ", " + durationText() + ", " + socText()
		}

		text: "Slot " + (slot + 1)
		secondaryText: summary()
		onClicked: Global.pageManager.pushPage(Qt.resolvedUrl("PageFlatpack2ScheduleSlot.qml").toString(),
				{ deviceUid: entry.deviceUid, slot: entry.slot })
	}

	GradientListView {
		model: VisibleItemModel {
			PrimaryListLabel {
				text: "Used when the schedule source is Internal, or Automatic and ESS is not present. The driver then takes nothing from ESS."
			}

			ListSpinBox {
				text: "Minimum SOC"
				caption: "0 = off: no charging outside the slots"
				suffix: " %"
				from: 0
				to: 100
				dataItem.uid: root.deviceUid + "/Settings/Schedule/MinSoc"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			SlotEntry { deviceUid: root.deviceUid; slot: 0 }
			SlotEntry { deviceUid: root.deviceUid; slot: 1 }
			SlotEntry { deviceUid: root.deviceUid; slot: 2 }
			SlotEntry { deviceUid: root.deviceUid; slot: 3 }
			SlotEntry { deviceUid: root.deviceUid; slot: 4 }
		}
	}
}
