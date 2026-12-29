import QtQuick
import Victron.GuiPlugins

/*
	Eltek Flatpack2 shelf: control state, charge window and manual override.

	Device-list page for product id 0xB091 (Victron generic alternator, shown by the driver as
	com.victronenergy.alternator.eltek_<if>). The GUI sets serviceUid when it opens the page. Paths are documented in docs/ARCHITECTURE.md section 6.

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
	readonly property PluginDataItem failsafeVoltage: PluginDataItem { uid: root.serviceUid + "/Control/FailsafeVoltage" }
	readonly property PluginDataItem eepromBlocked: PluginDataItem { uid: root.serviceUid + "/Control/EepromBlocked" }
	readonly property PluginDataItem storeHealthy: PluginDataItem { uid: root.serviceUid + "/Control/StoreHealthy" }
	readonly property PluginDataItem socState: PluginDataItem { uid: root.serviceUid + "/Soc/State" }
	readonly property PluginDataItem minSocMode: PluginDataItem { uid: root.serviceUid + "/Settings/Soc/MinSocMode" }
	readonly property PluginDataItem socReason: PluginDataItem { uid: root.serviceUid + "/Soc/Reason" }
	readonly property PluginDataItem scheduleSource: PluginDataItem { uid: root.serviceUid + "/Control/ScheduleSource" }

	// /Soc/State is invalid unless the driver runs with [soc] enabled = true.
	readonly property bool socEnabled: root.ours && root.socState.valid

	function reasonText(reason) {
		switch (reason) {
		case "mode_off": return "Mode is Off"
		case "override_on": return "Override: forced on"
		case "override_off": return "Override: forced off"
		case "schedule_open": return "Schedule: open"
		case "schedule_closed": return "Schedule: closed"
		case "no_schedule": return "No schedule set"
		case "schedule_unavailable": return "Schedule unreadable (parked)"
		case "zero_current": return "Zero current requested (parked)"
		case "clock_invalid": return "System clock not set"
		case "below_target": return "Below target SOC"
		case "target_reached": return "Target SOC reached"
		case "full_charge": return "Target 100%: charging for the whole window"
		case "min_soc_recovery": return "Recovering to minimum SOC"
		case "min_soc_restored": return "Minimum SOC restored"
		case "maintain_dc_loads": return "Supplying DC loads"
		case "maintain_idle": return "No DC load to supply"
		case "soc_invalid": return "SOC unavailable (window and DVCC only)"
		case "current_invalid": return "Battery current unavailable: acting as Stop"
		case "keep_charged": return "ESS keeps batteries charged"
		case "soc_above_band": return "SOC above target band (parked)"
		default: return reason ? String(reason) : "--"
		}
	}

	// /Control/Source is a DVCC state or a window reason.
	function sourceText(source) {
		switch (source) {
		case "dvcc": return "DVCC (BMS limits)"
		case "startup": return "Starting up"
		case "dvcc_lost": return "DVCC link lost (parked)"
		default: return root.reasonText(source)
		}
	}

	// /Control/ScheduleSource: the schedule the driver follows. "detecting" is Automatic before
	// it is known whether ESS is there (the shelf parks).
	function scheduleText(source) {
		if (source === "ess") {
			return "ESS schedule"
		}
		if (source === "internal") {
			return "Internal schedule"
		}
		return source === "detecting" ? "Detecting ESS..." : "--"
	}

	// 43.7 V (the protocol minimum) means off: below any resting battery voltage.
	function failsafeText() {
		if (!failsafeVoltage.valid) {
			return "--"
		}
		const volts = parseFloat(Number(failsafeVoltage.value).toFixed(2)) + " V"
		return failsafeVoltage.value <= 43.75 ? "Off (" + volts + ")" : "Charge at " + volts
	}

	function eepromBlockedText() {
		if (!eepromBlocked.valid) {
			return "--"
		}
		if (eepromBlocked.value !== 1) {
			return "OK"
		}
		return storeHealthy.valid && storeHealthy.value === 0 ? "STORE UNHEALTHY" : "LIMIT REACHED"
	}

	function socStateText(state) {
		switch (state) {
		case 1: return "Parked"
		case 2: return "Scheduled charging"
		case 3: return "Maintaining target SOC"
		case 4: return "Minimum SOC recovery"
		case 5: return "Maintaining minimum SOC"
		case 6: return "Full charge"
		case 7: return "Manual override"
		case 8: return "Fail safe"
		default: return "--"
		}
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
			preferredVisible: root.socEnabled
			text: "SOC control"
		}

		PluginListText {
			preferredVisible: root.socEnabled
			text: "State"
			secondaryText: root.socStateText(root.socState.valid ? root.socState.value : 0)
		}

		PluginListText {
			preferredVisible: root.socEnabled
			text: "Reason"
			secondaryText: root.reasonText(root.socReason.valid ? root.socReason.value : "")
		}

		PluginListQuantity {
			preferredVisible: root.socEnabled
			text: "SOC"
			unit: PluginUnit.Percentage
			decimals: 0
			dataItem.uid: root.serviceUid + "/Soc/Actual"
		}

		PluginListQuantity {
			preferredVisible: root.socEnabled
			text: "Target SOC"
			unit: PluginUnit.Percentage
			decimals: 0
			dataItem.uid: root.serviceUid + "/Soc/Target"
		}

		PluginListQuantity {
			preferredVisible: root.socEnabled
			text: "Minimum SOC"
			unit: PluginUnit.Percentage
			decimals: 0
			dataItem.uid: root.serviceUid + "/Soc/Minimum"
		}

		PluginListQuantity {
			preferredVisible: root.socEnabled
			text: "Battery current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Soc/NetCurrent"
		}

		PluginListQuantity {
			preferredVisible: root.socEnabled
			text: "Commanded current"
			unit: PluginUnit.Amp
			decimals: 1
			dataItem.uid: root.serviceUid + "/Soc/CommandedCurrent"
		}

		PluginPrimaryListLabel {
			preferredVisible: root.socEnabled
			text: "The target SOC (the open charge slot) and the minimum SOC come from the schedule in use: the ESS menus, or the internal schedule. Maintain supplies the DC loads at that SOC instead of stopping."
		}

		PluginListRadioButtonGroup {
			preferredVisible: root.socEnabled
			text: "Schedule source"
			caption: "Automatic uses the ESS schedule if ESS is present"
			dataItem.uid: root.serviceUid + "/Settings/Schedule/Source"
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: [
				{ display: "ESS", value: 0 },
				{ display: "Internal", value: 1 },
				{ display: "Automatic (ESS if present)", value: 2 }
			]
		}

		PluginListText {
			preferredVisible: root.socEnabled
			text: "Schedule in use"
			secondaryText: root.scheduleText(root.scheduleSource.valid ? root.scheduleSource.value : "")
		}

		PluginListNavigation {
			preferredVisible: root.socEnabled
			text: "Internal schedule"
			caption: "Charge slots and minimum SOC of the driver's own schedule"
			pageUrl: Qt.resolvedUrl("PageFlatpack2Schedule.qml")
			pageProperties: ({ deviceUid: root.serviceUid })
		}

		PluginListRadioButtonGroup {
			preferredVisible: root.socEnabled
			text: "At target SOC"
			dataItem.uid: root.serviceUid + "/Settings/Soc/ScheduledMode"
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: [
				{ display: "Stop", value: 0 },
				{ display: "Maintain", value: 1 }
			]
		}

		PluginListRadioButtonGroup {
			preferredVisible: root.socEnabled
			text: "At minimum SOC"
			dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocMode"
			writeAccessLevel: PluginAccessLevel.Installer
			optionModel: [
				{ display: "Stop", value: 0 },
				{ display: "Maintain", value: 1 }
			]
		}

		PluginListSpinBox {
			preferredVisible: root.socEnabled
			text: "Resume below target by"
			suffix: " %"
			from: 1
			to: 20
			dataItem.uid: root.serviceUid + "/Settings/Soc/ScheduledHysteresis"
			writeAccessLevel: PluginAccessLevel.Installer
		}

		PluginListSpinBox {
			preferredVisible: root.socEnabled && root.minSocMode.value === 0   // Stop only
			text: "Recover below minimum by"
			suffix: " %"
			from: 1
			to: 20
			dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocHysteresis"
			writeAccessLevel: PluginAccessLevel.Installer
		}

		PluginListSpinBox {
			preferredVisible: root.socEnabled
			text: "End maintenance above minimum by"
			suffix: " %"
			from: 1
			to: 20
			dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocExitMargin"
			writeAccessLevel: PluginAccessLevel.Installer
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

		PluginListQuantity {
			preferredVisible: root.ours
			text: "EEPROM writes"
			unit: PluginUnit.None
			decimals: 0
			dataItem.uid: root.serviceUid + "/Control/EepromWrites"
		}

		PluginListText {
			preferredVisible: root.ours
			text: "EEPROM write state"
			secondaryText: root.eepromBlockedText()
		}

		PluginPrimaryListLabel {
			preferredVisible: root.ours && root.eepromBlocked.valid && root.eepromBlocked.value === 1
			text: root.storeHealthy.valid && root.storeHealthy.value === 0
				? "The unit store is unreadable or cannot be saved: the driver will not write the fail-safe voltage. Charging and parking are not affected."
				: "EEPROM write limit reached: the driver will not write the fail-safe voltage. Charging and parking are not affected."
		}
	}
}
