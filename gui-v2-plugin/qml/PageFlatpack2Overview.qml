import QtQuick
import Victron.GuiPlugins

/*
	Eltek Flatpack2 shelf: control state, charge window and manual override.

	Device-list page for product id 0xB091 (Victron generic alternator, shown by the driver as
	com.victronenergy.alternator.eltek_<if>). The GUI sets serviceUid when it opens the page. Paths are documented in docs/ARCHITECTURE.md.

	Any other alternator with the same product id would also open this page, so every row is
	hidden unless /Mgmt/ProcessName is the Flatpack2 driver's (`ours`).
*/
PluginDevicePage {
	id: root

	title: "Flatpack2"

	readonly property PluginDataItem processName: PluginDataItem { uid: root.serviceUid + "/Mgmt/ProcessName" }
	readonly property bool ours: processName.valid && processName.value === "dbus-eltek-flatpack2"

	readonly property PluginDataItem windowOpen: PluginDataItem { uid: root.serviceUid + "/Control/WindowOpen" }
	readonly property PluginDataItem windowReason: PluginDataItem { uid: root.serviceUid + "/Control/WindowReason" }
	readonly property PluginDataItem nextChange: PluginDataItem { uid: root.serviceUid + "/Control/NextChange" }
	readonly property PluginDataItem overrideMode: PluginDataItem { uid: root.serviceUid + "/Control/Override" }
	readonly property PluginDataItem overrideExpires: PluginDataItem { uid: root.serviceUid + "/Control/OverrideExpires" }
	readonly property PluginDataItem controlSource: PluginDataItem { uid: root.serviceUid + "/Control/Source" }
	readonly property PluginDataItem failsafeMode: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeMode" }
	readonly property PluginDataItem failsafeVoltage: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeVoltage" }
	readonly property PluginDataItem eepromExceeded: PluginDataItem { uid: root.serviceUid + "/Control/EepromBudgetExceeded" }
	readonly property PluginDataItem failsafeVerified: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeVerified" }

	function reasonText(reason) {
		switch (reason) {
		case "mode_off": return "Mode is Off"
		case "override_on": return "Override: forced on"
		case "override_off": return "Override: forced off"
		case "schedule_open": return "ESS schedule: open"
		case "schedule_closed": return "ESS schedule: closed"
		case "no_schedule": return "No ESS schedule set"
		case "schedule_unavailable": return "ESS schedule unreadable (parked)"
		case "zero_current": return "Zero current requested (parked)"
		case "dvcc_no_voltage": return "DVCC sent no voltage: fallback voltage"
		case "clock_invalid": return "System clock not set"
		default: return reason ? String(reason) : "--"
		}
	}

	// /Control/Source is a DVCC/standalone/fallback source or a window reason.
	function sourceText(source) {
		switch (source) {
		case "dvcc": return "DVCC (BMS limits)"
		case "standalone": return "Standalone"
		case "startup": return "Starting up"
		case "fallback": return "Fallback (DVCC link lost)"
		case "off": return "Off"
		default: return root.reasonText(source)
		}
	}

	function failsafeText() {
		if (!failsafeMode.valid || !failsafeVoltage.valid) {
			return "--"
		}
		const volts = parseFloat(Number(failsafeVoltage.value).toFixed(2)) + " V"
		return failsafeMode.value === 1 ? "Charge at " + volts : "Off (" + volts + ")"
	}

	// None (no value) means the write has not been confirmed by a read-back.
	function failsafeVerifiedText() {
		return failsafeVerified.valid && failsafeVerified.value === 1 ? "Verified" : "unverified"
	}

	function timeText(unixSeconds) {
		return Qt.formatDateTime(new Date(unixSeconds * 1000), "ddd d MMM HH:mm")
	}

	PluginItemListView {
		PluginSettingsListHeader {
			preferredVisible: root.ours
			text: "Charge window"
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Control source"
			secondaryText: root.sourceText(root.controlSource.valid ? root.controlSource.value : "")
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Window"
			secondaryText: root.windowOpen.valid ? (root.windowOpen.value === 1 ? "Open" : "Closed") : "--"
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Reason"
			secondaryText: root.reasonText(root.windowReason.valid ? root.windowReason.value : "")
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Next change"
			secondaryText: root.nextChange.valid ? root.timeText(root.nextChange.value) : "--"
		}

		PluginSettingsListHeader {
			preferredVisible: root.ours
			text: "Output"
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "Target voltage"
			unit: PluginUnit.Volt_DC
			decimals: 2
			dataItem.uid: root.serviceUid + "/Control/TargetVoltage"
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "Target current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Control/TargetCurrent"
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "Bus voltage"
			unit: PluginUnit.Volt_DC
			decimals: 2
			dataItem.uid: root.serviceUid + "/Dc/0/Voltage"
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "Total current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Dc/0/Current"
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "Total power"
			unit: PluginUnit.Watt
			decimals: 0
			dataItem.uid: root.serviceUid + "/Dc/0/Power"
		}

		PluginSettingsListHeader {
			preferredVisible: root.ours
			text: "Manual override"
		}

		// Set the timeout first: the driver works out the expiry from it when the override is written.
		PluginListRadioButtonGroup {
			preferredVisible: root.ours
			text: "Override timeout"
			caption: "Applies the next time the override is set"
			dataItem.uid: root.serviceUid + "/Control/OverrideTimeout"
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: [
				{ display: "None (until changed)", value: 0 },
				{ display: "1 hour", value: 3600 },
				{ display: "2 hours", value: 7200 },
				{ display: "6 hours", value: 21600 }
			]
		}

		PluginListRadioButtonGroup {
			preferredVisible: root.ours
			text: "Override"
			dataItem.uid: root.serviceUid + "/Control/Override"
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: [
				{ display: "Auto (follow schedule)", value: 0 },
				{ display: "Force on", value: 1 },
				{ display: "Force off", value: 2 }
			]
		}

		PluginListText {
			text: "Override expires"
			preferredVisible: root.ours && root.overrideMode.valid && root.overrideMode.value !== 0 && root.overrideExpires.valid
			secondaryText: root.overrideExpires.valid ? root.timeText(root.overrideExpires.value) : "--"
		}

		PluginSettingsListHeader {
			preferredVisible: root.ours
			text: "Fail-safe and EEPROM"
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Comms failure fail-safe"
			caption: "Output of the rectifiers if the driver stops or CAN fails"
			secondaryText: root.failsafeText()
		}

		PluginListText {
			preferredVisible: root.ours
			text: "Fail-safe verified"
			caption: "Whether the written fail-safe voltage was read back from the units"
			secondaryText: root.failsafeVerifiedText()
		}

		PluginListQuantity {
			preferredVisible: root.ours
			text: "EEPROM writes"
			unit: PluginUnit.None
			decimals: 0
			dataItem.uid: root.serviceUid + "/Control/EepromWrites"
		}

		PluginListText {
			preferredVisible: root.ours
			text: "EEPROM write limit"
			secondaryText: root.eepromExceeded.valid ? (root.eepromExceeded.value === 1 ? "REACHED" : "OK") : "--"
		}

		PluginPrimaryListLabel {
			preferredVisible: root.ours && root.eepromExceeded.valid && root.eepromExceeded.value === 1
			text: "EEPROM write limit reached: the driver will not write the fail-safe voltage. Charging and parking are not affected."
		}
	}
}
