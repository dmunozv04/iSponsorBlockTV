# iSponsorBlockTV

[![ghcr.io Pulls](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fipitio.github.io%2Fbackage%2Fdmunozv04%2FiSponsorBlockTV%2Fisponsorblocktv.json&query=downloads&logo=github&label=ghcr.io%20pulls&style=flat)](https://ghcr.io/dmunozv04/isponsorblocktv)
[![Docker Pulls](https://img.shields.io/docker/pulls/dmunozv04/isponsorblocktv?logo=docker&style=flat)](https://hub.docker.com/r/dmunozv04/isponsorblocktv/)
[![GitHub Release](https://img.shields.io/github/v/release/dmunozv04/isponsorblocktv?logo=GitHub&style=flat)](https://github.com/dmunozv04/iSponsorBlockTV/releases/latest)
[![GitHub Repo stars](https://img.shields.io/github/stars/dmunozv04/isponsorblocktv?style=flat)](https://github.com/dmunozv04/isponsorblocktv)

iSponsorBlockTV is a self-hosted application that connects to your YouTube for TV
app (see compatibility below) and automatically skips segments (like Sponsors
or intros) in YouTube videos using the [SponsorBlock](https://sponsor.ajay.app/)
API. It can also auto mute and press the "Skip Ad" button the moment it becomes
available on YouTube ads.

## Installation

Check the [wiki](https://github.com/dmunozv04/iSponsorBlockTV/wiki/Installation)

## Compatibility

Legend: ✅ = Working, ❌ = Not working, ❔ = Not tested

Open an issue/pull request if you have tested a device that isn't listed here.

| Device             | Status |
|:-------------------|:------:|
| Apple TV           |   ✅*   |
| Samsung TV (Tizen) |   ✅    |
| LG TV (WebOS)      |   ✅    |
| Android TV         |   ✅    |
| Chromecast         |   ✅    |
| Google TV          |   ✅    |
| Roku               |   ✅    |
| Fire TV            |   ✅    |
| CCwGTV             |   ✅    |
| Nintendo Switch    |   ✅    |
| Xbox One/Series    |   ✅    |
| Playstation 4/5    |   ✅    |

*Ad muting won't work when using AirPlay to send the audio to another speaker.

** Shorts aren't fully supported due to limitations on YouTube's side.
A single short can be seen by either selecting the "Disconnect" option in the
 warning shown
or by long pressing the thumbnail to open the menu and clicking play from there

## Usage

Run iSponsorBlockTV on a computer that has network access. It doesn't need to
be on the same network as the device, only access to youtube.com is required.

Auto discovery will require the computer to be on the same network as the device
during setup.
The device can also be manually added to iSponsorBlockTV with a YouTube TV code.
This code can be found in the settings page of your YouTube TV application.

## Configuration

The easiest way to create `config.json` is the built-in setup, but you can also
write it by hand and place it in the data directory (`/app/data` in Docker). Start
from [config.json.template](config.json.template).

| Key                    | Default             | Description |
|:-----------------------|:--------------------|:------------|
| `devices`              | `[]`                | Devices to connect to. At least one is required, see below. |
| `skip_categories`      | `["sponsor"]`       | Segment categories to skip: `sponsor`, `selfpromo`, `intro`, `outro`, `music_offtopic`, `interaction`, `exclusive_access`, `preview`, `filler`, `hook`. |
| `skip_count_tracking`  | `true`              | Tell SponsorBlock when a segment is skipped, so its skip count goes up. |
| `mute_ads`             | `false`             | Mute YouTube ads. |
| `skip_ads`             | `false`             | Press "Skip Ad" as soon as it's available. |
| `minimum_skip_length`  | `1`                 | Only skip segments longer than this, in seconds. |
| `auto_play`            | `true`              | Whether autoplay is enabled on the device. |
| `join_name`            | `"iSponsorBlockTV"` | Name used when connecting to the device. |
| `apikey`               | `""`                | YouTube Data API v3 key. Only needed for `channel_whitelist`. |
| `channel_whitelist`    | `[]`                | Channels where nothing is skipped, each with an `id` and a `name`. |
| `use_proxy`            | `false`             | Use the proxy set in environment variables such as `HTTPS_PROXY` (aiohttp's [`trust_env`](https://docs.aiohttp.org/en/stable/client_reference.html)). |
| `sponsorblock_api_url` | `"https://sponsor.ajay.app/api/"` | SponsorBlock server to use. |

Each entry in `devices` has:

- `screen_id`: identifies the device. You only get it by pairing, so run the
  setup once (on any computer) and copy it from the generated file.
- `name`: a name of your choice.
- `offset`: how much earlier to skip, in milliseconds. Use it if skips happen
  too late. Defaults to `0`.

Remove the example `channel_whitelist` entry from the template if you don't use it:
iSponsorBlockTV won't start with a whitelist and no `apikey`.

## Libraries used

- [pyytlounge](https://github.com/FabioGNR/pyytlounge) Used to interact with the
  device
- asyncio and [aiohttp](https://github.com/aio-libs/aiohttp)
- [async-cache](https://github.com/iamsinghrajat/async-cache)
- [Textual](https://github.com/textualize/textual/) Used for the amazing new
  graphical configurator
- [ssdp](https://github.com/codingjoe/ssdp) Used for auto discovery

## Projects using this project

- [Home Assistant Addon](https://github.com/bertybuttface/addons/tree/main/isponsorblocktv)

## Contributing

1. Fork it (<https://github.com/dmunozv04/iSponsorBlockTV/fork>)
2. Create your feature branch (`git checkout -b my-new-feature`)
3. Commit your changes (`git commit -am 'Add some feature'`)
4. Push to the branch (`git push origin my-new-feature`)
5. Create a new Pull Request

## Contributors

[![Contributors](https://contrib.rocks/image?repo=dmunozv04/iSponsorBlockTV)](https://github.com/dmunozv04/iSponsorBlockTV/graphs/contributors)

Made with [contrib.rocks](https://contrib.rocks).

## License

[![GNU GPLv3](https://www.gnu.org/graphics/gplv3-127x51.png)](https://www.gnu.org/licenses/gpl-3.0.en.html)
