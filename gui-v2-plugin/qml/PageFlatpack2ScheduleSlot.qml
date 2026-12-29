import QtQuick
import Victron.GuiPlugins

/*
	One slot of the driver's own charge schedule, /Settings/Schedule/<slot>/... Opened from
	PageFlatpack2Schedule.qml, which sets deviceUid (the service uid of the driver) and slot (0..4).

	Each value is written as soon as it is changed, so a half-edited slot can take effect. Day is
	therefore set last, and the slot is disabled while it is edited.

	Start and Duration are whole seconds, which the driver requires as integers. gui-v2 plugins have
	no time selector, so each is set as hours and minutes with two option lists; the minutes go in
	steps of 5, and a value that was set differently is shown as it is until changed.
*/
PluginPage {
	id: root

	property string deviceUid
	property int slot: 0
	readonly property string base: deviceUid + "/Settings/Schedule/" + slot

	readonly property PluginDataItem start: PluginDataItem { uid: root.base + "/Start" }
	readonly property PluginDataItem duration: PluginDataItem { uid: root.base + "/Duration" }

	function pad(n) {
		return (n < 10 ? "0" : "") + n
	}

	// Option lists: `count` entries of `step` each, shown as "<n><suffix>". A value is the number itself.
	function options(count, step, suffix, padded) {
		const list = []
		for (let i = 0; i < count; ++i) {
			list.push({ display: (padded ? pad(i * step) : String(i * step)) + suffix, value: i * step })
		}
		return list
	}

	// Whole seconds of a data item, or -1 if it is missing or not a number.
	function seconds(item) {
		return item.valid && typeof item.value === "number" && isFinite(item.value) ? Math.floor(item.value) : -1
	}

	// The current hours and minutes of a data item, or -1 for each.
	function hours(item) {
		return seconds(item) < 0 ? -1 : Math.floor(seconds(item) / 3600)
	}

	function minutes(item) {
		return seconds(item) < 0 ? -1 : Math.floor(seconds(item) % 3600 / 60)
	}

	// Index of a number in an option list of `step`, or -1 if it is not one of them.
	function indexOf(value, step) {
		return value >= 0 && value % step === 0 ? value / step : -1
	}

	// Writes hours and minutes as whole seconds, at most `limit`. The part that is not changed is
	// the item's current value, or 0 if that is unknown.
	function write(item, newHours, newMinutes, limit) {
		item.setValue(Math.min(limit, Math.round(newHours * 3600 + newMinutes * 60)))
	}

	title: "Slot " + (slot + 1)

	PluginItemListView {
		PluginPrimaryListLabel {
			text: "Each value applies as soon as it is changed. Set Day to Disabled first, change the other values, then set Day last."
		}

		PluginListRadioButtonGroup {
			text: "Day"
			dataItem.uid: root.base + "/Day"
			writeAccessLevel: PluginAccessLevel.Installer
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

		PluginListRadioButtonGroup {
			text: "Start hour"
			currentIndex: root.hours(root.start)
			interactive: root.start.valid
			updateDataOnClick: false
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: root.options(24, 1, "", true)
			onOptionClicked: (index) => root.write(root.start, index, Math.max(0, root.minutes(root.start)), 86399)
		}

		PluginListRadioButtonGroup {
			text: "Start minute"
			currentIndex: root.indexOf(root.minutes(root.start), 5)
			defaultSecondaryText: root.minutes(root.start) < 0 ? "--" : root.pad(root.minutes(root.start))
			interactive: root.start.valid
			updateDataOnClick: false
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: root.options(12, 5, "", true)
			onOptionClicked: (index) => root.write(root.start, Math.max(0, root.hours(root.start)), index * 5, 86399)
		}

		PluginListRadioButtonGroup {
			text: "Duration hours"
			caption: "At most 24 h"
			currentIndex: root.hours(root.duration)
			defaultSecondaryText: root.hours(root.duration) < 0 ? "--" : root.hours(root.duration) + " h"
			interactive: root.duration.valid
			updateDataOnClick: false
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: root.options(25, 1, " h", false)
			onOptionClicked: (index) => root.write(root.duration, index, Math.max(0, root.minutes(root.duration)), 86400)
		}

		PluginListRadioButtonGroup {
			text: "Duration minutes"
			currentIndex: root.indexOf(root.minutes(root.duration), 5)
			defaultSecondaryText: root.minutes(root.duration) < 0 ? "--" : root.minutes(root.duration) + " min"
			interactive: root.duration.valid
			updateDataOnClick: false
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: root.options(12, 5, " min", false)
			onOptionClicked: (index) => root.write(root.duration, Math.max(0, root.hours(root.duration)), index * 5, 86400)
		}

		PluginListSpinBox {
			text: "Target SOC"
			caption: "100 = charge for the whole slot"
			suffix: " %"
			from: 0
			to: 100
			dataItem.uid: root.base + "/Soc"
			writeAccessLevel: PluginAccessLevel.Installer
		}
	}
}
