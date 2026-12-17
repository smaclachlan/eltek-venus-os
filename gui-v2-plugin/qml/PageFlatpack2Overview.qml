import QtQuick
import Victron.GuiPlugins

/*
	Eltek Flatpack2 shelf: control state, charge window and manual override.

	Device-list page for product id 0xA1F2 (com.victronenergy.alternator.eltek_<if>). The GUI
	sets serviceUid when it opens the page. Paths are documented in docs/ARCHITECTURE.md.
*/
PluginDevicePage {
	id: root

	title: "Flatpack2"

	readonly property PluginDataItem windowOpen: PluginDataItem { uid: root.serviceUid + "/Control/WindowOpen" }
	readonly property PluginDataItem windowReason: PluginDataItem { uid: root.serviceUid + "/Control/WindowReason" }
	readonly property PluginDataItem nextChange: PluginDataItem { uid: root.serviceUid + "/Control/NextChange" }
	readonly property PluginDataItem overrideMode: PluginDataItem { uid: root.serviceUid + "/Control/Override" }
	readonly property PluginDataItem overrideExpires: PluginDataItem { uid: root.serviceUid + "/Control/OverrideExpires" }
	readonly property PluginDataItem failsafeMode: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeMode" }
	readonly property PluginDataItem failsafeVoltage: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeVoltage" }
	readonly property PluginDataItem eepromExceeded: PluginDataItem { uid: root.serviceUid + "/Control/EepromBudgetExceeded" }

	function reasonText(reason) {
		switch (reason) {
		case "mode_off": return "Mode is Off"
		case "override_on": return "Override: forced on"
		case "override_off": return "Override: forced off"
		case "schedule_open": return "ESS schedule: open"
		case "schedule_closed": return "ESS schedule: closed"
		case "soc_target": return "ESS SoC target reached"
		case "no_schedule": return "No ESS schedule set"
		case "clock_invalid": return "System clock not set"
		default: return reason ? String(reason) : "--"
		}
	}

	function failsafeText() {
		if (!failsafeMode.valid || !failsafeVoltage.valid) {
			return "--"
		}
		const volts = parseFloat(Number(failsafeVoltage.value).toFixed(2)) + " V"
		return failsafeMode.value === 1 ? "Charge at " + volts : "Off (" + volts + ")"
	}

	function timeText(unixSeconds) {
		return Qt.formatDateTime(new Date(unixSeconds * 1000), "ddd d MMM HH:mm")
	}

	PluginItemListView {
		PluginSettingsListHeader {
			text: "Charge window"
		}

		PluginListText {
			text: "Control source"
			dataItem.uid: root.serviceUid + "/Control/Source"
		}

		PluginListText {
			text: "Window"
			secondaryText: root.windowOpen.valid ? (root.windowOpen.value === 1 ? "Open" : "Closed") : "--"
		}

		PluginListText {
			text: "Reason"
			secondaryText: root.reasonText(root.windowReason.valid ? root.windowReason.value : "")
		}

		PluginListText {
			text: "Next change"
			secondaryText: root.nextChange.valid ? root.timeText(root.nextChange.value) : "--"
		}

		PluginSettingsListHeader {
			text: "Output"
		}

		PluginListQuantity {
			text: "Target voltage"
			unit: PluginUnit.Volt_DC
			decimals: 2
			dataItem.uid: root.serviceUid + "/Control/TargetVoltage"
		}

		PluginListQuantity {
			text: "Target current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Control/TargetCurrent"
		}

		PluginListQuantity {
			text: "Bus voltage"
			unit: PluginUnit.Volt_DC
			decimals: 2
			dataItem.uid: root.serviceUid + "/Dc/0/Voltage"
		}

		PluginListQuantity {
			text: "Total current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Dc/0/Current"
		}

		PluginListQuantity {
			text: "Total power"
			unit: PluginUnit.Watt
			decimals: 0
			dataItem.uid: root.serviceUid + "/Dc/0/Power"
		}

		PluginSettingsListHeader {
			text: "Manual override"
		}

		// Set the timeout first: the driver works out the expiry from it when the override is written.
		PluginListRadioButtonGroup {
			text: "Override timeout"
			caption: "Applies the next time the override is set"
			dataItem.uid: root.serviceUid + "/Control/OverrideTimeout"
			writeAccessLevel: PluginAccessLevel.User
			optionModel: [
				{ display: "None (until changed)", value: 0 },
				{ display: "1 hour", value: 3600 },
				{ display: "2 hours", value: 7200 },
				{ display: "6 hours", value: 21600 }
			]
		}

		PluginListRadioButtonGroup {
			text: "Override"
			dataItem.uid: root.serviceUid + "/Control/Override"
			writeAccessLevel: PluginAccessLevel.User
			optionModel: [
				{ display: "Auto (follow schedule)", value: 0 },
				{ display: "Force on", value: 1 },
				{ display: "Force off", value: 2 }
			]
		}

		PluginListText {
			text: "Override expires"
			preferredVisible: root.overrideMode.valid && root.overrideMode.value !== 0 && root.overrideExpires.valid
			secondaryText: root.overrideExpires.valid ? root.timeText(root.overrideExpires.value) : "--"
		}

		PluginSettingsListHeader {
			text: "Fail-safe and EEPROM"
		}

		PluginListText {
			text: "Comms failure fail-safe"
			caption: "Output of the rectifiers if the driver stops or CAN fails"
			secondaryText: root.failsafeText()
		}

		PluginListQuantity {
			text: "EEPROM writes"
			unit: PluginUnit.None
			decimals: 0
			dataItem.uid: root.serviceUid + "/Control/EepromWrites"
		}

		PluginListText {
			text: "EEPROM write limit"
			secondaryText: root.eepromExceeded.valid ? (root.eepromExceeded.value === 1 ? "REACHED" : "OK") : "--"
		}

		PluginPrimaryListLabel {
			preferredVisible: root.eepromExceeded.valid && root.eepromExceeded.value === 1
			text: "EEPROM write limit reached: the driver will not write the fail-safe voltage. Charging and parking are not affected."
		}
	}
}
