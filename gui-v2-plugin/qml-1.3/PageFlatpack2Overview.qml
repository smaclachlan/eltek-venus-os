import QtQuick
import Victron.VenusOS

/*
	Eltek Flatpack2 shelf: control state, charge window and manual override.

	Device-list page for product id 0xB091 (Victron generic alternator, shown by the driver as
	com.victronenergy.alternator.eltek_<if>). The GUI sets device when it opens the page. Paths are documented in docs/ARCHITECTURE.md section 6.

	Any other alternator with the same product id would also open this page, so every row is
	hidden unless /Mgmt/ProcessName is the Flatpack2 driver's (`ours`).
*/
DeviceListPluginPage {
	id: root

	title: "Flatpack2"

	// 1.4 plugin pages get serviceUid; 1.3 passes the Device.
	readonly property string serviceUid: device.serviceUid

	readonly property VeQuickItem processName: VeQuickItem { uid: root.serviceUid + "/Mgmt/ProcessName" }
	readonly property bool ours: processName.valid && processName.value === "dbus-eltek-flatpack2"

	readonly property VeQuickItem windowOpen: VeQuickItem { uid: root.serviceUid + "/Control/WindowOpen" }
	readonly property VeQuickItem windowReason: VeQuickItem { uid: root.serviceUid + "/Control/WindowReason" }
	readonly property VeQuickItem nextChange: VeQuickItem { uid: root.serviceUid + "/Control/NextChange" }
	readonly property VeQuickItem overrideMode: VeQuickItem { uid: root.serviceUid + "/Control/Override" }
	readonly property VeQuickItem overrideExpires: VeQuickItem { uid: root.serviceUid + "/Control/OverrideExpires" }
	readonly property VeQuickItem controlSource: VeQuickItem { uid: root.serviceUid + "/Control/Source" }
	readonly property VeQuickItem failsafeVoltage: VeQuickItem { uid: root.serviceUid + "/Control/FailsafeVoltage" }
	readonly property VeQuickItem eepromBlocked: VeQuickItem { uid: root.serviceUid + "/Control/EepromBlocked" }
	readonly property VeQuickItem storeHealthy: VeQuickItem { uid: root.serviceUid + "/Control/StoreHealthy" }
	readonly property VeQuickItem socState: VeQuickItem { uid: root.serviceUid + "/Soc/State" }
	readonly property VeQuickItem minSocMode: VeQuickItem { uid: root.serviceUid + "/Settings/Soc/MinSocMode" }
	readonly property VeQuickItem socReason: VeQuickItem { uid: root.serviceUid + "/Soc/Reason" }
	readonly property VeQuickItem scheduleSource: VeQuickItem { uid: root.serviceUid + "/Control/ScheduleSource" }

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

	GradientListView {
		model: VisibleItemModel {
			SettingsListHeader {
				preferredVisible: root.ours
				text: "Charge window"
			}

			ListText {
				preferredVisible: root.ours
				text: "Control source"
				secondaryText: root.sourceText(root.controlSource.valid ? root.controlSource.value : "")
			}

			ListText {
				preferredVisible: root.ours
				text: "Window"
				secondaryText: root.windowOpen.valid ? (root.windowOpen.value === 1 ? "Open" : "Closed") : "--"
			}

			ListText {
				preferredVisible: root.ours
				text: "Reason"
				secondaryText: root.reasonText(root.windowReason.valid ? root.windowReason.value : "")
			}

			ListText {
				preferredVisible: root.ours
				text: "Next change"
				secondaryText: root.nextChange.valid ? root.timeText(root.nextChange.value) : "--"
			}

			SettingsListHeader {
				preferredVisible: root.ours
				text: "Output"
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "Target voltage"
				unit: VenusOS.Units_Volt_DC
				decimals: 2
				dataItem.uid: root.serviceUid + "/Control/TargetVoltage"
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "Target current"
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.serviceUid + "/Control/TargetCurrent"
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "Bus voltage"
				unit: VenusOS.Units_Volt_DC
				decimals: 2
				dataItem.uid: root.serviceUid + "/Dc/0/Voltage"
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "Total current"
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.serviceUid + "/Dc/0/Current"
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "Total power"
				unit: VenusOS.Units_Watt
				decimals: 0
				dataItem.uid: root.serviceUid + "/Dc/0/Power"
			}

			SettingsListHeader {
				preferredVisible: root.socEnabled
				text: "SOC control"
			}

			ListText {
				preferredVisible: root.socEnabled
				text: "State"
				secondaryText: root.socStateText(root.socState.valid ? root.socState.value : 0)
			}

			ListText {
				preferredVisible: root.socEnabled
				text: "Reason"
				secondaryText: root.reasonText(root.socReason.valid ? root.socReason.value : "")
			}

			ListQuantity {
				preferredVisible: root.socEnabled
				text: "SOC"
				unit: VenusOS.Units_Percentage
				decimals: 0
				dataItem.uid: root.serviceUid + "/Soc/Actual"
			}

			ListQuantity {
				preferredVisible: root.socEnabled
				text: "Target SOC"
				unit: VenusOS.Units_Percentage
				decimals: 0
				dataItem.uid: root.serviceUid + "/Soc/Target"
			}

			ListQuantity {
				preferredVisible: root.socEnabled
				text: "Minimum SOC"
				unit: VenusOS.Units_Percentage
				decimals: 0
				dataItem.uid: root.serviceUid + "/Soc/Minimum"
			}

			ListQuantity {
				preferredVisible: root.socEnabled
				text: "Battery current"
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.serviceUid + "/Soc/NetCurrent"
			}

			ListQuantity {
				preferredVisible: root.socEnabled
				text: "Commanded current"
				unit: VenusOS.Units_Amp
				decimals: 1
				dataItem.uid: root.serviceUid + "/Soc/CommandedCurrent"
			}

			PrimaryListLabel {
				preferredVisible: root.socEnabled
				text: "The target SOC (the open charge slot) and the minimum SOC come from the schedule in use: the ESS menus, or the internal schedule. Maintain supplies the DC loads at that SOC instead of stopping."
			}

			ListRadioButtonGroup {
				preferredVisible: root.socEnabled
				text: "Schedule source"
				caption: "Automatic uses the ESS schedule if ESS is present"
				dataItem.uid: root.serviceUid + "/Settings/Schedule/Source"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "ESS", value: 0 },
					{ display: "Internal", value: 1 },
					{ display: "Automatic (ESS if present)", value: 2 }
				]
			}

			ListText {
				preferredVisible: root.socEnabled
				text: "Schedule in use"
				secondaryText: root.scheduleText(root.scheduleSource.valid ? root.scheduleSource.value : "")
			}

			ListNavigation {
				preferredVisible: root.socEnabled
				text: "Internal schedule"
				caption: "Charge slots and minimum SOC of the driver's own schedule"
				onClicked: Global.pageManager.pushPage(Qt.resolvedUrl("PageFlatpack2Schedule.qml").toString(),
						{ deviceUid: root.serviceUid })
			}

			ListRadioButtonGroup {
				preferredVisible: root.socEnabled
				text: "At target SOC"
				dataItem.uid: root.serviceUid + "/Settings/Soc/ScheduledMode"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "Stop", value: 0 },
					{ display: "Maintain", value: 1 }
				]
			}

			ListRadioButtonGroup {
				preferredVisible: root.socEnabled
				text: "At minimum SOC"
				dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocMode"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "Stop", value: 0 },
					{ display: "Maintain", value: 1 }
				]
			}

			ListSpinBox {
				preferredVisible: root.socEnabled
				text: "Resume below target by"
				suffix: " %"
				from: 1
				to: 20
				dataItem.uid: root.serviceUid + "/Settings/Soc/ScheduledHysteresis"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			ListSpinBox {
				preferredVisible: root.socEnabled && root.minSocMode.value === 0   // Stop only
				text: "Recover below minimum by"
				suffix: " %"
				from: 1
				to: 20
				dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocHysteresis"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			ListSpinBox {
				preferredVisible: root.socEnabled
				text: "End maintenance above minimum by"
				suffix: " %"
				from: 1
				to: 20
				dataItem.uid: root.serviceUid + "/Settings/Soc/MinSocExitMargin"
				writeAccessLevel: VenusOS.User_AccessType_Installer
			}

			SettingsListHeader {
				preferredVisible: root.ours
				text: "Manual override"
			}

			// Set the timeout first: the driver works out the expiry from it when the override is written.
			ListRadioButtonGroup {
				preferredVisible: root.ours
				text: "Override timeout"
				caption: "Applies the next time the override is set"
				dataItem.uid: root.serviceUid + "/Control/OverrideTimeout"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "None (until changed)", value: 0 },
					{ display: "1 hour", value: 3600 },
					{ display: "2 hours", value: 7200 },
					{ display: "6 hours", value: 21600 }
				]
			}

			ListRadioButtonGroup {
				preferredVisible: root.ours
				text: "Override"
				dataItem.uid: root.serviceUid + "/Control/Override"
				writeAccessLevel: VenusOS.User_AccessType_Installer
				optionModel: [
					{ display: "Auto (follow schedule)", value: 0 },
					{ display: "Force on", value: 1 },
					{ display: "Force off", value: 2 }
				]
			}

			ListText {
				text: "Override expires"
				preferredVisible: root.ours && root.overrideMode.valid && root.overrideMode.value !== 0 && root.overrideExpires.valid
				secondaryText: root.overrideExpires.valid ? root.timeText(root.overrideExpires.value) : "--"
			}

			SettingsListHeader {
				preferredVisible: root.ours
				text: "Fail-safe and EEPROM"
			}

			ListText {
				preferredVisible: root.ours
				text: "Comms failure fail-safe"
				caption: "Output of the rectifiers if the driver stops or CAN fails"
				secondaryText: root.failsafeText()
			}

			ListQuantity {
				preferredVisible: root.ours
				text: "EEPROM writes"
				unit: VenusOS.Units_None
				decimals: 0
				dataItem.uid: root.serviceUid + "/Control/EepromWrites"
			}

			ListText {
				preferredVisible: root.ours
				text: "EEPROM write state"
				secondaryText: root.eepromBlockedText()
			}

			PrimaryListLabel {
				preferredVisible: root.ours && root.eepromBlocked.valid && root.eepromBlocked.value === 1
				text: root.storeHealthy.valid && root.storeHealthy.value === 0
					? "The unit store is unreadable or cannot be saved: the driver will not write the fail-safe voltage. Charging and parking are not affected."
					: "EEPROM write limit reached: the driver will not write the fail-safe voltage. Charging and parking are not affected."
			}
		}
	}
}
