# Onkyo Network Player

[![Check](https://github.com/benbraun/ha-onkyo/actions/workflows/check.yml/badge.svg)](https://github.com/benbraun/ha-onkyo/actions/workflows/check.yml)
[![Release](https://img.shields.io/github/v/release/benbraun/ha-onkyo)](https://github.com/benbraun/ha-onkyo/releases/latest)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=benbraun&repository=ha-onkyo&category=integration)

See what your Onkyo receiver is playing and control it from the Home Assistant media card.
This community fork adds network playback features to the built-in Onkyo integration.

> **This integration replaces the built-in `onkyo` integration for every receiver on this Home Assistant instance.**
> Keep your existing entries enabled. The fork reuses the same domain and entity identifiers.
> Home Assistant will warn about a custom integration. Core updates to Onkyo will only take effect
> once incorporated into this fork or after you remove the override.

## Compatibility

- Home Assistant **2026.12.2** or newer. The test suite targets 2026.12.2. Check the [release notes](https://github.com/benbraun/ha-onkyo/releases) before upgrading Core.
- A network-connected Onkyo or compatible Pioneer receiver with eISCP enabled. The TX-NR6050 is the reference model. Other models and firmware versions can expose different controls.
- Network playback, artwork and browsing depend on what the receiver and active music service report. The main zone has the most features. HDMI audio alone does not provide track metadata.

## Install through HACS

1. Make a Home Assistant backup. If you already maintain a manual `custom_components/onkyo` override, save a copy outside the configuration directory and remove the old folder before installing.
2. [Open this custom repository in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=benbraun&repository=ha-onkyo&category=integration). Alternatively, open **HACS → ⋮ → Custom repositories**, enter `https://github.com/benbraun/ha-onkyo`, choose **Integration** and select **Add**.
3. Find **Onkyo Network Player** in HACS, download the latest release and restart Home Assistant.
4. Open **Settings → Devices & services**. If your receiver was already configured, check its existing media player. You do not need to add it again.

This is a [custom repository](https://www.hacs.xyz/docs/publish/include/) because it overrides a Core integration. It will only appear in HACS after you add it.

For a manual install, download **onkyo.zip** from the [latest release](https://github.com/benbraun/ha-onkyo/releases/latest), extract it inside your configuration directory's `custom_components` folder and restart. The resulting path should be `custom_components/onkyo/manifest.json`.

## Set up a new receiver

Turn on network control on the receiver. Enable network standby if you want to power it on remotely.
In **Settings → Devices & services**, accept the discovered receiver or select **Add integration → Onkyo Network Player**. Choose **Onkyo discovery** or enter the receiver's IP address or hostname manually. Confirm the sources, listening modes and volume resolution for your model.

Use **Configure** to rename or filter sources and listening modes and set a maximum volume. For example, with a 50% limit, 100% on the Home Assistant slider maps to 50% on the receiver. This setting only affects control through the integration.

## Use the network player

- Select a network or USB source and start a track. The media player shows playback state, title, artist, album, elapsed time and cover art when available. If the receiver serves the previous image for a new cover URL, the integration checks again up to twice.
- Use the media card to play, pause, skip or stop. Seek, shuffle and repeat depend on the active service. The receiver pushes updates over the local network.
- Open **Browse media** on the main player to explore advertised services and presets. Browsing can change the receiver's active menu. Reopen the browser if the menu changes elsewhere.
- Look on the device page for supported tone, level, Bluetooth, dimmer and sleep timer controls. Receivers with a compatible DLNA renderer can also play reachable media URLs.

For example, this action opens service `0A` on receivers that advertise it. Replace the entity ID and service code with values for your receiver. Use the media browser to select a service interactively.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.receiver
data:
  media_content_type: onkyo_net
  media_content_id: service/0A
```

The existing `media_player.onkyo_select_hdmi_output` action remains available. Use `entity_id` and `hdmi_output` in the action data, for example `out` for the main HDMI output or `out-sub` for the secondary output on supported models.

## Troubleshooting and privacy

**Receiver unavailable** — Check network standby, the configured address and local connectivity. Try manual entry if discovery cannot cross your network segments. Close other receiver-control clients if the connection keeps dropping.

**Missing controls or stale artwork** — Verify the active input and try another track. Some services share artwork across tracks or omit it entirely. Artwork is fetched from the receiver or a URL allowed by Home Assistant, with a 4 MiB limit. Media URLs used for playback must be reachable by the receiver.

**Reporting problems** — [Open an issue here](https://github.com/benbraun/ha-onkyo/issues) for this fork. Include the receiver model, firmware, integration version and Home Assistant version. Review diagnostics and logs for personal details, custom input names and media URLs before sharing. For sensitive reports, see the [security policy](https://github.com/benbraun/ha-onkyo/blob/main/SECURITY.md).

## Update or return to Core

Install updates through HACS and restart Home Assistant. To revert, remove the downloaded integration in HACS or remove only `custom_components/onkyo` for a manual install. Restart Home Assistant **without deleting the receiver's configuration entry**. Core will handle the receiver again. Controls added by this fork will no longer be available, so check any automations that use them.

## Source and license

Based on [Home Assistant Core's Onkyo integration](https://github.com/home-assistant/core/tree/47ffe7523cc35a27d9c63d7bf89319b75e8f9f00/homeassistant/components/onkyo) and [Artur Pragacz's aioonkyo](https://github.com/arturpragacz/aioonkyo).
The integration bundles a [pinned aioonkyo fork](https://github.com/benbraun/aioonkyo/tree/90a8cd487bef29ec623187493b3de8cc2498be6e) in a private Python namespace. No separate pip installation is needed.

See [development instructions](https://github.com/benbraun/ha-onkyo/blob/main/CONTRIBUTING.md), [credits and notices](https://github.com/benbraun/ha-onkyo/blob/main/custom_components/onkyo/NOTICE) and the [GPLv3 license](https://github.com/benbraun/ha-onkyo/blob/main/LICENSE.md). The original Home Assistant portions retain their Apache 2.0 license.
