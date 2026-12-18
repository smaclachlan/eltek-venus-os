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
		case "clock_invalid": return "System clock not set"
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
