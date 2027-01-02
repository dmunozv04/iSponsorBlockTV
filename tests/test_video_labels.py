import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from iSponsorBlockTV.api_helpers import ApiHelper

VID_ID = "0mwVApc0l4o"
OTHER_VID_ID = "xqjbWpbJLtg"


def _config(**overrides):
    defaults = {
        "apikey": "",
        "skip_categories": ["sponsor"],
        "channel_whitelist": [],
        "skip_count_tracking": False,
        "devices": [],
        "minimum_skip_length": 1,
        "sponsorblock_api_url": "https://sponsor.ajay.app/api/",
        "respect_full_video_labels": True,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _response(payload, status=200):
    response = AsyncMock()
    response.status = status
    response.__aenter__.return_value = response
    response.__aexit__.return_value = None
    if isinstance(payload, Exception):
        response.json = AsyncMock(side_effect=payload)
    else:
        response.json = AsyncMock(return_value=payload)
    response.text = AsyncMock(
        return_value=json.dumps(payload) if not isinstance(payload, Exception) else ""
    )
    return response


def _segments_response():
    return _response(
        [
            {
                "videoID": VID_ID,
                "segments": [
                    {
                        "segment": [0.0, 100.0],
                        "UUID": "uuid-1",
                        "locked": 1,
                        "category": "sponsor",
                        "actionType": "skip",
                    }
                ],
            }
        ]
    )


def _labels_response(entries):
    return _response(
        [{"videoID": vid, "segments": [{"category": cat} for cat in cats]} for vid, cats in entries]
    )


def _session(*responses):
    session = AsyncMock()
    session.get = MagicMock(side_effect=list(responses))
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["sponsor", "exclusive_access"])
async def test_full_video_label_disables_skipping(category):
    vid_id_hashed = sha256(VID_ID.encode("utf-8")).hexdigest()[:4]
    session = _session(_labels_response([(VID_ID, [category])]), _segments_response())
    helper = ApiHelper(_config(), session)
    segments = await helper.get_segments(VID_ID)
    assert segments == []
    assert session.get.call_args_list[0].args[0].endswith(f"videoLabels/{vid_id_hashed}")


@pytest.mark.asyncio
async def test_hash_prefix_collision_does_not_suppress_other_video():
    session = _session(
        _labels_response([(OTHER_VID_ID, ["sponsor"]), (VID_ID, ["podcast"])]),
        _segments_response(),
    )
    helper = ApiHelper(_config(), session)
    segments = await helper.get_segments(VID_ID)
    assert segments == [{"start": 0.0, "end": 100.0, "UUID": ["uuid-1"]}]


@pytest.mark.asyncio
async def test_non_full_video_label_keeps_segments():
    session = _session(_labels_response([(VID_ID, ["podcast"])]), _segments_response())
    helper = ApiHelper(_config(), session)
    segments = await helper.get_segments(VID_ID)
    assert segments == [{"start": 0.0, "end": 100.0, "UUID": ["uuid-1"]}]


@pytest.mark.asyncio
async def test_toggle_disables_full_video_label_check():
    session = _session(_segments_response())
    helper = ApiHelper(_config(respect_full_video_labels=False), session)
    segments = await helper.get_segments(VID_ID)
    assert segments == [{"start": 0.0, "end": 100.0, "UUID": ["uuid-1"]}]
    assert session.get.call_count == 1


@pytest.mark.parametrize(
    "failure",
    [
        _response({}, status=500),
        _response(json.JSONDecodeError("bad json", "", 0)),
        TimeoutError(),
    ],
    ids=["http-500", "invalid-json", "timeout"],
)
@pytest.mark.asyncio
async def test_video_labels_failure_does_not_break_segments(failure):
    session = _session(failure, _segments_response())
    helper = ApiHelper(_config(), session)
    segments = await helper.get_segments(VID_ID)
    assert segments == [{"start": 0.0, "end": 100.0, "UUID": ["uuid-1"]}]
