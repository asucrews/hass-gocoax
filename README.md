# goCoax MoCA for Home Assistant

![goCoax Logo](https://raw.githubusercontent.com/rsnodgrass/hass-gocoax/main/img/logo.png)

Sensors for monitoring [goCoax](https://gocoax.com/) MoCA adapters and the associated mesh networks.

![release_badge](https://img.shields.io/github/release/rsnodgrass/hass-gocoax.svg)
![release_date](https://img.shields.io/github/release-date/rsnodgrass/hass-gocoax.svg)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/custom-components/hacs)
![beta_badge](https://img.shields.io/badge/maturity-Beta-yellow.png)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Buy Me A Coffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg)](https://buymeacoffee.com/DYks67r)

## Models Supported

| Manufacturer | Model   | MoCA Speed | Ethernet Port | Supported | Known Working Firmware |
|--------------|---------|:----------:|:-------------:|:---------:|:-------------:|
| goCoax       | MA2500D | 2.5        | 2.5 GbE       | YES       | 2.0.11 |
| goCoax       | MA2500C | 2.5        | 2.5 GbE       | YES       | 3.0.5 |
| goCoax       | WF-803M | 2.5        | 1.0 GbE       | YES       | 1.0.12 |
| Frontier     | FCA252  | 2.5        | 1.0 GbE       | YES       | |
| Frontier     | WF-803T / FCA251 | 2.5 | 1.0 GbE    | YES       | |

**NOTE: To ensure sensor data is properly read from the adapters, it is recommended that you update to the LATEST FIRMWARE offered by [goCoax Support](https://www.gocoax.com/support), or one of the firmwares listed in the above table. However, upgrading firmware MAY reset settings on the adapter.**

### MA2500D firmware 2.0.16.0 validation

The HTTP client and numeric status decoding have been tested against two MA2500D
adapters reporting firmware 2.0.16.0. The firmware uses POST requests for status
getters, including paths ending in `/GET`, and requires its CSRF session cookie.
The versions/models in the table above were listed previously; the updated client
still needs hardware regression testing on those other firmware/model combinations.

Requests are restricted to reviewed status pages and getter operations. No
configuration, reboot, firmware upload or password/key getter is called. Management
authentication uses unencrypted HTTP; use a trusted network and a unique password.
Unavailable optional values remain unknown, and connection failures mark entities
unavailable. Frequency-band and encryption sensors describe configured flags.

## Installation

Make sure [Home Assistant Community Store (HACS)](https://github.com/custom-components/hacs) is installed. This integration is part of the default HACS store (though can also be added manually using repository: `rsnodgrass/hass-gocoax`)

### Configuration

The goCoax MoCA unit IP address must be accessible from the Home Assistant host. Either set a static IP on the goCoax admin panel or use static DHCP assignment.

Add via the Home Assistant UI: **Settings > Devices & Services > Add Integration > goCoax**

- **Host**: IP address of your goCoax adapter
- **Username**: Admin username (default: `admin`)
- **Password**: Admin password (default: `gocoax`)

## Sensors

### Binary Sensors

| Sensor | Description |
|--------|-------------|
| Link Status | MoCA network connectivity (on = connected) |
| Network Controller | Whether this adapter is the MoCA Network Controller |
| Encryption Enabled | MoCA privacy/encryption status |

### Sensors

| Sensor | Description |
|--------|-------------|
| MoCA Version | Protocol version (2.0, 2.5) |
| MAC Address | Adapter's unique MAC address |
| IP Address | Adapter's IP address |
| Node ID | MoCA network node identifier |
| Network Peers | Count of other adapters on the MoCA network |
| TX Packets | Ethernet transmit packet count (with ok/bad/dropped attributes) |
| RX Packets | Ethernet receive packet count (with ok/bad/dropped attributes) |
| PHY TX Rate | Physical layer transmit rate to each peer (Mbps) |
| PHY RX Rate | Physical layer receive rate from each peer (Mbps) |
| Frequency Band | Operating frequency band (D-Low, D-High, Extended-D) |
| Lowest Operating Frequency | LOF in MHz |
| Channel Count | Number of bonded MoCA channels |

### Device Info

The following information is shown in the device details:

- Model name
- Firmware version
- Configuration URL (link to adapter web UI)

Model and firmware image fields remain unknown when no verified metadata source
is available. An embedded SoC SDK version is not treated as the firmware image
version. SNR and power fields likewise remain unknown without a verified source.

## Options

After initial setup, you can configure:

- **Update Interval**: How often to poll the adapter (60-3600 seconds, default: 300)

Values saved by older versions below 60 seconds keep working but run at
60 seconds; they are only rewritten when you save the options form.

## Polling

Each adapter is checked every update interval. Every check reads the
fast-changing values: link status, network controller role, node ID, MoCA
version, peer count, packet counters, and the adapter's MAC address. The
MAC is verified on every poll, so a different adapter answering at the
same address is never recorded under an entry that has this adapter's MAC
as its unique ID.

Values that rarely change are re-read at least every 30 minutes instead of
every check (with an update interval above 30 minutes, every check reads
everything): PHY speeds to and from each peer, peer MoCA versions,
frequency band, lowest operating frequency, channel count, and encryption
state.
They are also re-read right away when the network itself changes (a node
joins or leaves, the controller moves, the node ID changes, or the link
drops). Between full reads the last values are kept, so a speed or peer
change can take up to 30 minutes to show up. The lighter schedule is meant
to reduce the load on the adapter's management interface.

When an adapter stops answering, it is checked again after 60 seconds,
then at the normal interval, then less and less often (doubling up to
every 15 minutes, or the interval when that is longer), until it answers
again. A rejected login or a different adapter answering also gets that
first 60-second re-check, then stays at the interval. The log records one
line when an adapter stops answering and one when it is back, for example:

`goCoax at 192.0.2.10 stopped answering (refused) after 55.0 h and 3200 requests since it last answered after an outage or since start; next check in 60 s`

The word in brackets says how the last attempt failed: `timeout` (no
answer at all), `refused` (connection refused), `unreachable` (no route to
the adapter), `reset` (connection dropped), `http_<status>`, `bad_response`,
or `auth` (login rejected), `wrong_adapter` (another adapter answers at
the address), or `other`. The hours and the request count run from when
the adapter last came back, or from when polling started. One entry's
diagnostics (Download diagnostics on the integration page) carries the
same counters in a `polling` section.

## Changing the adapter's address

If your adapter gets a new IP address (for example, after a router restart),
the integration usually follows it on its own. When Home Assistant hears the
adapter's address announcement on the local network, it notes the new address,
and checks it with the stored login only after the stored address stops
working for this adapter: the stored address goes unanswered twice in a row,
a different adapter answers there, or it rejects the login. Once the adapter
answers at the new address with the same identity, the entry moves over.
The two checks happen about a minute apart (a check right away when the
announcement arrives, then a re-check 60 seconds later), so a move is
usually followed within a minute or two, whatever the update interval.
Nothing is written from the announcement alone: until then, the entry keeps
polling the old address. This only works on the same network segment, or through a router integration
in Home Assistant whose device trackers report the adapter's IP and MAC. That
path runs when those trackers are added: at start or when that integration
reloads.

A few things to know:

- A device on the local network that pretends to be your adapter while the
  real one is unreachable would be sent the stored login each time Home
  Assistant checks that address, which can repeat for up to an hour after an
  announcement. Use a password for the adapter that you don't use anywhere
  else.
- Entries set up with a hostname are left alone. Automatic following only
  applies to entries with an IP address.
- If the login stops working, the integration first spends 10 minutes
  checking whether the adapter simply moved before asking for a new password.
  The prompt appears at the first check after those 10 minutes, so at long
  intervals it can take a while longer to show up.
- To move an entry yourself, go to Settings > Devices & services >
  goCoax > ⋮ > Reconfigure and enter the new address (same adapter only; a
  different adapter aborts the flow). Entity IDs keep their names.

## Future Enhancements

The following features are planned for future releases:

- **Device Tracker**: Track devices on the MoCA network by MAC address
- **Configuration Options**: Band selection, encryption toggle (pending API write support)
- **SNR/Power Level Sensors**: Signal-to-noise ratio and power levels (pending endpoint discovery)

## See Also

- [Official goCoax Support Forum](https://www.gocoax.com/forum)
- [goCoax Product Page](https://www.gocoax.com/products)

## Contributing

Contributions are welcome! If you have a goCoax adapter and want to help improve the integration:

1. Collect status getter responses locally only when needed; normal debug logging does not emit raw responses
2. Anonymize MAC addresses and remove credentials, session cookies, CSRF tokens, keys and other identifiers before sharing endpoint data
3. Report issues or submit pull requests on GitHub

```yaml
logger:
  logs:
    custom_components.gocoax: debug
```

### Regression tests

The portable client suite uses a loopback HTTP server and anonymized two-adapter
fixtures. HA tests use an isolated test core with mocked device transport; they
do not connect to a running HA instance.

```sh
python -m pip install aiohttp pytest pytest-asyncio ruff
python -m pytest tests_client -q
python -m ruff check custom_components tests_client tools
# In a separate Linux environment using Python 3.14:
python -m pip install -c "https://raw.githubusercontent.com/home-assistant/core/2026.10.4/homeassistant/package_constraints.txt" "homeassistant==2026.10.4" "pytest-homeassistant-custom-component==0.13.375"
python -m pytest tests -q
```

See [VALIDATION.md](VALIDATION.md) for the hardware/test baseline and limitations.

## Support

This integration is maintained in my free time. Sponsorship directly funds new device support and faster updates.

[![Buy Me a Coffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg)](https://buymeacoffee.com/DYks67r)
