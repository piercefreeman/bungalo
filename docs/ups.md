# Least-privilege UPS monitoring

## Before upgrading

The SSH client now requires verified device keys in `~/.bungalo/ssh/ups-known_hosts` on the Docker host. Use OpenSSH known_hosts format, one entry per device address, matching `nut.managed_hardware.local_ip`. Copy entries from an already verified connection or compare the fingerprints with the appliance console. Use mode 700 for the directory and 600 for the file. A missing or changed key fails closed. Confirm that every client passes its health check before relying on shutdown automation.

## Give one driver access to one UPS

Use the host’s NUT service to run `usbhid-ups` as the dedicated `nut` user. Confirm the hardware IDs with `lsusb`. For the CyberPower 0764:0601, check the packaged udev rules first. If needed, install this rule in `/etc/udev/rules.d/70-bungalo-ups.rules` on the host.

```udev
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0764", ATTR{idProduct}=="0601", GROUP="nut", MODE="0660"
```

Add the serial number match if more than one identical unit is present. The bus and device numbers can change after a reconnect. No application account needs membership in the root group.

Configure the host's `ups.conf` entry as follows.

```ini
[ups]
    driver = usbhid-ups
    port = auto
    vendorid = 0764
    productid = 0601
```

Bind `upsd` only to loopback. The application reads status without NUT administrative credentials. Retain the host's local low-battery protection and test that its shutdown timing allows the appliances to stop first.

1. Schedule a maintenance window on mains power. Back up the existing NUT configuration and note the enabled services and masks. Only one driver can claim the UPS at a time.
2. Stop the bundled driver before activating the host driver. Reload the device rule and enable the distribution's NUT driver, server and local monitor. Verify `upsc ups@localhost ups.status` and `upsc ups@localhost battery.charge` against the physical UPS.
3. Set `external = true` in the existing `[nut]` section. Start Bungalo on the host network without USB mounts. Verify fresh telemetry and each SSH health check. If either fails, stop host NUT, restore the earlier configuration and restart the bundled driver.
4. A privileged Docker-in-Docker container can still access host devices. For enforced isolation, run the media and home automation containers independently and remove privileged mode from the application. Removing the USB mount alone does not enforce that boundary.

## Limit each appliance key

Keep independent recovery access. Where the appliance supports persistent OpenSSH restrictions, use a dedicated UPS key with `restrict`, a `from=` limit for the server's reserved LAN source addresses and a forced command. Do not replace the only administrative key. Verify the appliance retains restrictions across firmware upgrades.

The forced command must compare the entire original command to two literal strings. Accept `echo "Connection test"` as a harmless health check and map only `sudo shutdown -h now` to the appliance's fixed, administrator-approved poweroff operation. Reject everything else, including empty requests. Never evaluate the supplied text. Disable PTY and all forwarding. Avoid an unconditional shutdown command because the health check runs every five minutes.

Test the health check and a denied harmless command using the restricted key before removing its unrestricted authorization. Keep a separate verified recovery path. Schedule any full power-loss test with an operator present.
