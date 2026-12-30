# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""ASR benchmark: bundle switching, measurement, pricing, quality and the CLI."""

from __future__ import annotations

import asyncio
import json

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner

from lma_load.asr_benchmark import bundles, measure, quality
from lma_load.cli import load_command
from lma_load.drivers import ws_streaming_driver as ws
from lma_load.scenarios import asr_benchmark as bench

VM = "microvm-6f9b00bb-a70e-3cfc-8591-9a028360b9d2"
T0 = 1_793_200_000.0
TEMPLATE = (
    "Mappings:\n  AsrDefaults:\n    Engine:\n      ModelBundle: parakeet-tdt-v3-sortformer\n"
    '      MaxMeetingSeconds: "14400"\nResources:\n  ASRMICROVMSTACK:\n    Properties:\n'
    "      TemplateURL: https://s3.us-east-1.amazonaws.com/lma-1234-us-east-1/lma/0.3/asr.yaml\n"
)
RATES = measure.Rates(
    vcpu_second=0.00002, gb_second=0.000004, transcribe_second=0.0002, source="test"
)


def _line(call: str, text: str, kind: str = "ASR") -> str:
    return f"INFO [14:05:20.688]: [{kind}]: [{call}] - {text}"


def test_the_bundle_line_is_the_only_change_to_the_template() -> None:
    rewritten = bundles.rewrite_bundle(TEMPLATE, "parakeet-tdt-v3-titanet-small")
    assert rewritten == TEMPLATE.replace(
        "parakeet-tdt-v3-sortformer", "parakeet-tdt-v3-titanet-small"
    )


@pytest.mark.parametrize("template", ["Mappings: {}\n", TEMPLATE + "      ModelBundle: other\n"])
def test_a_template_without_exactly_one_bundle_line_is_refused(template: str) -> None:
    with pytest.raises(ValueError, match="expected one"):
        bundles.rewrite_bundle(template, "x")


@pytest.mark.parametrize(
    "url",
    [
        "https://s3.us-east-1.amazonaws.com/lma-1234-us-east-1/lma/asr.yaml",
        "https://lma-1234-us-east-1.s3.us-east-1.amazonaws.com/lma/asr.yaml",
    ],
)
def test_the_template_bucket_is_read_from_a_nested_template_url(url: str) -> None:
    assert bundles.template_bucket(f"      TemplateURL: {url}\n") == "lma-1234-us-east-1"


def test_bundle_ids_are_checked_against_the_repository_catalog() -> None:
    catalog = bundles.load_catalog()
    assert "parakeet-tdt-v3-titanet-small" in catalog
    bundles.validate_bundles(["parakeet-tdt-v3-titanet-small"], catalog)
    with pytest.raises(ValueError, match="unknown bundle"):
        bundles.validate_bundles(["no-such-bundle"], catalog)


class _FakeWaiter:
    def __init__(self, cfn) -> None:
        self.cfn = cfn

    def wait(self, **kwargs) -> None:
        self.cfn.bundle = self.cfn.pending


class _FakePaginator:
    def __init__(self, pages: list[dict]) -> None:
        self.pages = pages

    def paginate(self, **kwargs):
        return iter(self.pages)


class _FakeCfn:
    def __init__(self, bundle: str, fail_with: str | None = None) -> None:
        self.bundle = bundle
        self.pending = bundle
        self.updates: list[dict] = []
        self.fail_with = fail_with
        self.statuses: list[str] = []
        self.nested: dict[str, str] = {}
        self.nested_templates: dict[str, str] = {}

    def get_paginator(self, name: str):
        summaries = [
            {
                "LogicalResourceId": logical,
                "PhysicalResourceId": physical,
                "ResourceType": "AWS::CloudFormation::Stack",
            }
            for logical, physical in self.nested.items()
        ]
        return _FakePaginator([{"StackResourceSummaries": summaries}])

    def describe_stack_resource(self, **kwargs):
        return {"StackResourceDetail": {"PhysicalResourceId": "nested-asr"}}

    def describe_stacks(self, StackName: str):
        if StackName == "nested-asr":
            return {
                "Stacks": [
                    {"Outputs": [{"OutputKey": "AsrModelBundleId", "OutputValue": self.bundle}]}
                ]
            }
        status = self.statuses.pop(0) if self.statuses else "UPDATE_COMPLETE"
        return {
            "Stacks": [
                {
                    "StackStatus": status,
                    "Parameters": [
                        {"ParameterKey": "AdminEmail"},
                        {"ParameterKey": "EnableMicrovmAsr"},
                    ],
                    "Capabilities": ["CAPABILITY_IAM"],
                }
            ]
        }

    def get_template(self, StackName: str = "", **kwargs):
        if StackName in self.nested_templates:
            return {"TemplateBody": self.nested_templates[StackName]}
        return {"TemplateBody": TEMPLATE}

    def update_stack(self, **kwargs):
        if self.fail_with:
            raise ClientError(
                {"Error": {"Code": "ValidationError", "Message": self.fail_with}}, "UpdateStack"
            )
        self.updates.append(kwargs)
        self.pending = kwargs["TemplateURL"].rsplit("lma-main-", 1)[1].removesuffix(".yaml")

    def get_waiter(self, name: str):
        return _FakeWaiter(self)


class _FakeS3:
    meta = type("Meta", (), {"endpoint_url": "https://s3.us-east-1.amazonaws.com"})()

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket: str, Key: str):
        import io

        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def get_paginator(self, name: str):
        contents = [{"Key": key} for _, key in self.objects]
        return _FakePaginator([{"Contents": contents}])

    def delete_objects(self, Bucket: str, Delete: dict) -> None:
        for item in Delete["Objects"]:
            self.objects.pop((Bucket, item["Key"]), None)


class _FakeSession:
    region_name = "us-east-1"

    def __init__(self, cfn: _FakeCfn) -> None:
        self.cfn, self.s3 = cfn, _FakeS3()

    def client(self, name: str, **kwargs):
        return {"cloudformation": self.cfn, "s3": self.s3}[name]


def test_switching_updates_the_stack_with_every_parameter_kept() -> None:
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-sortformer"))
    assert bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")
    (update,) = session.cfn.updates
    assert update["Parameters"] == [
        {"ParameterKey": "AdminEmail", "UsePreviousValue": True},
        {"ParameterKey": "EnableMicrovmAsr", "UsePreviousValue": True},
    ]
    assert update["Capabilities"] == ["CAPABILITY_IAM"]
    assert update["TemplateURL"] == (
        "https://s3.us-east-1.amazonaws.com/lma-1234-us-east-1/"
        "asr-benchmark/asrb-1/lma-main-parakeet-tdt-v3-titanet-small.yaml"
    )
    body = session.s3.objects[
        ("lma-1234-us-east-1", "asr-benchmark/asrb-1/lma-main-parakeet-tdt-v3-titanet-small.yaml")
    ]
    assert b"ModelBundle: parakeet-tdt-v3-titanet-small" in body


def test_a_stack_already_on_the_bundle_is_not_updated() -> None:
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-titanet-small"))
    assert not bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")
    assert session.cfn.updates == []


def test_a_stack_update_with_nothing_to_change_counts_as_no_switch() -> None:
    session = _FakeSession(_FakeCfn("a", fail_with="No updates are to be performed."))
    assert not bundles.switch_bundle(session, "LMA-dev", "b", "asrb-1")


def test_a_switch_is_refused_when_a_published_nested_template_differs_from_the_deployed_one() -> None:
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-sortformer"))
    session.cfn.nested = {"ASRMICROVMSTACK": "nested-asr-stack"}
    session.cfn.nested_templates = {"nested-asr-stack": "Resources: {deployed: 1}\n"}
    session.s3.objects[("lma-1234-us-east-1", "lma/0.3/asr.yaml")] = b"Resources: {republished: 2}\n"

    with pytest.raises(bundles.StaleTemplatesError, match="ASRMICROVMSTACK"):
        bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")
    assert session.cfn.updates == []


def test_a_published_template_that_differs_only_in_non_ascii_characters_is_current() -> None:
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-sortformer"))
    session.cfn.nested = {"ASRMICROVMSTACK": "nested-asr-stack"}
    session.cfn.nested_templates = {"nested-asr-stack": "# a ? b\nResources: {}\n"}
    session.s3.objects[("lma-1234-us-east-1", "lma/0.3/asr.yaml")] = "# a \u2014 b\nResources: {}\n".encode()

    assert bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")


def test_a_switch_waits_for_a_stack_that_is_still_updating(monkeypatch) -> None:
    monkeypatch.setattr(bundles.time, "sleep", lambda s: None)
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-sortformer"))
    session.cfn.statuses = ["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"]

    assert bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")
    assert session.cfn.statuses == []


def test_a_runs_uploaded_templates_are_deleted_and_no_others() -> None:
    session = _FakeSession(_FakeCfn("a"))
    session.s3.objects = {
        ("b", "asr-benchmark/run-1/lma-main-x.yaml"): b"",
        ("b", "asr-benchmark/run-1/lma-main-y.yaml"): b"",
    }
    assert bundles.delete_run_templates(session, "b", "run-1") == 2
    assert session.s3.objects == {}


def test_the_transcribe_price_comes_from_exactly_one_streaming_audio_product() -> None:
    def product(usagetype: str) -> dict:
        return {"product": {"attributes": {"usagetype": usagetype}}}

    assert measure.streaming_audio_products([product("USE1-StreamingAudio")]) == [
        product("USE1-StreamingAudio")
    ]
    with pytest.raises(LookupError):
        measure.streaming_audio_products([product("USE1-StreamingAudio"), product("StreamingAudio")])
    with pytest.raises(LookupError):
        measure.streaming_audio_products([product("USE1-MedicalStreamingAudio")])


def test_a_microvm_run_is_read_from_the_transcriber_log() -> None:
    run = measure.parse_transcriber(
        [
            (T0, _line("bench", f"Acquired ASR MicroVM {VM} in 13.3s")),
            (T0 + 1638, _line("bench", f"released ASR MicroVM {VM}")),
        ]
    )
    assert (run.microvm_id, run.released - run.acquired, run.fell_back) == (VM, 1638, False)


def test_transcribe_requests_are_billed_per_request_with_the_minimum() -> None:
    run = measure.parse_transcriber(
        [
            (
                T0,
                _line(
                    "bench",
                    "Initializing Transcribe streaming - no existing sessionId",
                    "TRANSCRIBING",
                ),
            ),
            (
                T0 + 200,
                _line("bench", "Attempting to restart session. Retry count: 0", "TRANSCRIBING"),
            ),
            (
                T0 + 201,
                _line(
                    "bench",
                    "Retry Transcribe streaming attempt 0 - use existing sessionId",
                    "TRANSCRIBING",
                ),
            ),
            (
                T0 + 205,
                _line(
                    "bench", "Call ended; not (re)starting transcription session.", "TRANSCRIBING"
                ),
            ),
        ]
    )
    assert run.transcribe_seconds() == (204, 215)


def _engine_log() -> list[tuple[float, str]]:
    return [
        (
            T0,
            "session a start: sample_rate=16000 interim_results=True engine=two_pass bundle=b-1 word_timestamps=False",
        ),
        (
            T0 + 60,
            "engine load: 10.00 of 16 cores (62%) over the last 60s, 2 session(s), rss=2306MB",
        ),
        (
            T0 + 120,
            "engine load: 2.00 of 16 cores (12%) over the last 60s, 2 session(s), rss=2401MB",
        ),
        (
            T0 + 150,
            "session a end (graceful): frames_in=1 bytes_in=1 (~149.0s audio) recognizer_events=1",
        ),
        (T0 + 180, "[hooks] stop"),
    ]


def test_the_engine_log_gives_cpu_memory_bundle_and_audio() -> None:
    engine = measure.parse_engine(_engine_log())
    assert (engine.bundle, engine.engine, engine.cores, engine.peak_rss_mb) == (
        "b-1",
        "two_pass",
        16,
        2401,
    )
    assert engine.avg_cores == pytest.approx(6.0)
    assert engine.peak_cores == 10.0
    assert engine.span == 180


def test_vcpus_below_the_baseline_are_billed_at_the_baseline() -> None:
    engine = measure.parse_engine(_engine_log())
    assert engine.billed_vcpu_seconds(180, 4.0) == pytest.approx(10 * 60 + 4 * 60 + 4 * 60)


def test_a_microvm_run_is_priced_from_memory_lifetime_and_billed_vcpus() -> None:
    transcriber = measure.parse_transcriber(
        [
            (T0, _line("b", f"Acquired ASR MicroVM {VM} in 5s")),
            (T0 + 200, _line("b", f"released ASR MicroVM {VM}")),
        ]
    )
    m = measure.price_microvm(transcriber, measure.parse_engine(_engine_log()), 8192, RATES, 150)
    assert m.microvm_seconds == 200
    assert m.billed_vcpu_seconds == pytest.approx(600 + 240 + 4 * 80)
    assert m.cost == pytest.approx(8 * 200 * 0.000004 + (600 + 240 + 320) * 0.00002)
    assert m.audio_seconds == 149.0
    assert m.transcribe_equivalent == pytest.approx(149 * 0.0002)
    assert m.used_vcpu_seconds == pytest.approx(720)
    assert m.cost_at_used_cores == pytest.approx(8 * 200 * 0.000004 + 720 * 0.00002)
    assert m.to_dict()["cost_at_used_cores_per_audio_hour"] == pytest.approx(
        (8 * 200 * 0.000004 + 720 * 0.00002) / 149 * 3600
    )


def test_the_repository_price_table_supplies_fallback_rates() -> None:
    path = measure.find_pricing_file()
    assert path is not None
    rates = measure.rates_from_pricing_file(path)
    assert rates.vcpu_second > 0 and rates.gb_second > 0 and rates.transcribe_second > 0


def test_a_transcribe_run_bills_the_audio_plus_a_minimum_per_reconnect() -> None:
    transcriber = measure.TranscriberRun(requests=[(T0, T0 + 100), (T0 + 101, T0 + 160)])
    m = measure.price_transcribe(transcriber, RATES, 150)
    assert m.audio_seconds == 150
    assert m.cost == pytest.approx((150 + 15) * 0.0002)
    short = measure.price_transcribe(measure.TranscriberRun(requests=[(T0, T0 + 5)]), RATES, 5)
    assert short.cost == pytest.approx(15 * 0.0002)


def test_the_lowest_price_tier_is_used() -> None:
    dims = {
        "a": {"beginRange": "15000000", "pricePerUnit": {"USD": "0.0003"}},
        "b": {"beginRange": "0", "pricePerUnit": {"USD": "0.0005"}},
    }
    assert (
        measure._first_tier([{"terms": {"OnDemand": {"t": {"priceDimensions": dims}}}}]) == 0.0005
    )


@pytest.mark.parametrize(
    ("reference", "hypothesis", "expected"),
    [
        ("the cat sat", "the cat sat", 0.0),
        ("the cat sat", "the bat sat", 1 / 3),
        ("the cat sat", "the cat", 1 / 3),
        ("the cat", "the big cat", 1 / 2),
        ("", "", 0.0),
    ],
)
def test_word_error_rate(reference: str, hypothesis: str, expected: float) -> None:
    assert quality.word_error_rate(
        quality.normalise(reference), quality.normalise(hypothesis)
    ) == pytest.approx(expected)


def test_case_and_punctuation_do_not_count_as_errors() -> None:
    assert quality.normalise("Hello, World! It's") == ["hello", "world", "it's"]


class _FakeDdb:
    def __init__(self, pages: list[list[dict]]) -> None:
        self.pages = pages
        self.calls: list[dict] = []

    def query(self, **kwargs):
        self.calls.append(kwargs)
        index = len(self.calls) - 1
        page = {"Items": self.pages[index]}
        if index + 1 < len(self.pages):
            page["LastEvaluatedKey"] = {"PK": {"S": str(index)}}
        return page


def _item(start: float, channel: str, speaker: str, text: str) -> dict:
    return {
        "Channel": {"S": channel},
        "Speaker": {"S": speaker},
        "StartTime": {"N": str(start)},
        "EndTime": {"N": str(start + 1)},
        "Transcript": {"S": text},
    }


def test_segments_are_read_across_pages_in_time_order() -> None:
    ddb = _FakeDdb([[_item(5, "REMOTE", "A", "later")], [_item(1, "LOCAL", "Me", "first")]])
    segments = quality.read_segments(ddb, "table", "call")
    assert [s.text for s in segments] == ["first", "later"]
    assert ddb.calls[1]["ExclusiveStartKey"] == {"PK": {"S": "0"}}
    assert ddb.calls[0]["ExpressionAttributeValues"][":pk"] == {"S": "trs#call"}


def test_a_summary_counts_rows_words_and_speakers_per_channel() -> None:
    segments = [
        quality.Segment("REMOTE", "Other (spk_0)", 0, 1, "hello there"),
        quality.Segment("REMOTE", "Other (spk_1)", 1, 2, "hi"),
        quality.Segment("LOCAL", "Me", 2, 3, "good morning"),
    ]
    reference = quality.Reference(
        [quality.Segment("", "", 0, 0, "hello there hi good morning")], False
    )
    summary = quality.summarise(segments, reference)
    assert summary["rows"] == 3 and summary["words"] == 5
    assert summary["accuracy"]["all"]["wer"] == 0.0
    assert summary["speakers"] == {"LOCAL": ["Me"], "REMOTE": ["Other (spk_0)", "Other (spk_1)"]}


def test_normalisation_ignores_fillers_spelling_variants_and_number_forms() -> None:
    assert quality.normalise("Um, OK so 21 people... uh, organisation") == quality.normalise(
        "okay so twenty one people organization"
    )
    assert quality.normalise("105") == ["one", "hundred", "five"]


def test_alignment_splits_errors_into_swapped_missing_and_extra() -> None:
    result = quality.align(["a", "b", "c", "d"], ["a", "x", "c", "d", "e"])
    assert result["wer"] == pytest.approx(2 / 4)
    assert (result["swapped"], result["missing"], result["extra"]) == (0.25, 0.0, 0.25)
    assert quality.align(["a", "b", "c", "d"], ["a", "c", "d"])["missing"] == 0.25


def test_an_stm_reference_is_read_per_channel() -> None:
    reference = quality.parse_stm(
        ";; comment\n"
        "meeting 0 alice 0.0 2.0 <o,f0,female> hello there\n"
        "meeting 0 bob 2.0 3.0 hi\n"
        "meeting mic me 1.0 2.0 good morning\n"
    )
    assert reference.by_channel
    assert reference.words("REMOTE") == ["hello", "there", "hi"]
    assert reference.words("LOCAL") == ["good", "morning"]
    assert reference.speakers("REMOTE") == 2


def test_an_stm_reference_with_an_unknown_channel_is_refused() -> None:
    with pytest.raises(ValueError, match="channel"):
        quality.parse_stm("meeting 7 alice 0 1 hello\n")


def test_scoring_against_an_stm_reference_is_per_channel() -> None:
    reference = quality.parse_stm(
        "m 0 alice 0 2 hello there\nm 0 bob 2 3 hi\nm 1 me 1 2 good morning\n"
    )
    segments = [
        quality.Segment("LOCAL", "Me", 1, 2, "good morning"),
        quality.Segment("REMOTE", "Other (spk_0)", 2, 3, "hi"),
        quality.Segment("REMOTE", "Other (spk_0)", 0, 1, "hello there"),
    ]
    scored = quality.score(segments, reference)
    assert scored["REMOTE"]["wer"] == 0.0 and scored["LOCAL"]["wer"] == 0.0
    assert scored["REMOTE"]["reference_speakers"] == 2


def test_runs_put_transcribe_first_and_name_each_meeting() -> None:
    params = bench.AsrBenchmarkParams(wav_path="x.wav", bundles=["a", "b"], transcribe=True)
    runs = bench.plan_runs(params)
    assert [(r.label, r.engine) for r in runs] == [
        ("transcribe", "transcribe"),
        ("a", "microvm"),
        ("b", "microvm"),
    ]
    assert bench.call_id_for("asrb-1", runs[1]) == "asr-bench-asrb-1-a"
    assert bench.start_metadata(runs[1], params) == {
        "asrEngine": "microvm",
        "diarizeSystemChannel": True,
        "diarizeMicChannel": False,
    }
    assert bench.estimate(runs, 600, current="a")["bundle_switches"] == 1


def test_an_empty_plan_is_refused() -> None:
    with pytest.raises(ValueError, match="nothing to run"):
        bench.plan_runs(bench.AsrBenchmarkParams(wav_path="x.wav"))


def _two_runs() -> list[dict]:
    return [
        {
            "label": "transcribe",
            "engine": "transcribe",
            "segments": [quality.Segment("REMOTE", "A", 0, 1, "one two three").__dict__],
        },
        {
            "label": "b",
            "engine": "microvm",
            "measurement": {"cost": 0.5},
            "segments": [quality.Segment("REMOTE", "A", 0, 1, "one too three").__dict__],
        },
    ]


def test_without_a_reference_the_table_has_no_wer_and_the_json_keeps_the_agreement() -> None:
    results = _two_runs()
    bench.compare(results, None)
    assert "accuracy" not in results[1]["quality"]
    assert results[1]["agreement_with_transcribe"]["REMOTE"]["wer"] == pytest.approx(1 / 3)
    table = bench.render_table(results, RATES)
    assert "WER" not in table and "vs Transcribe" not in table
    assert "$0.500" in table and "$/audio h, used cores" in table


def test_with_a_reference_the_table_shows_wer_per_channel_and_speakers_against_it() -> None:
    results = _two_runs()
    reference = quality.parse_stm("m 0 alice 0 1 one two three\nm 0 bob 1 2 four\n")
    bench.compare(results, reference)
    table = bench.render_table(results, RATES, reference)
    assert "WER meeting" in table and "WER microphone" in table
    assert "50.0% (25.0% / 25.0% / 0.0%)" in table
    assert "REMOTE 1 of 2" in table


class _FakeSocket:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, data) -> None:
        self.sent.append(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


def test_play_once_sends_the_file_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ws, "CHUNK_SIZE_MS", 1)
    sock, progress = _FakeSocket(), {"sent": 0}
    asyncio.run(ws._send_paced(sock, b"abcdefghij", 4, 999, True, progress))
    assert sock.sent == [b"abcd", b"efgh", b"ij"]
    assert progress["sent"] == 10


def test_the_start_frame_carries_the_engine_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets

    sock = _FakeSocket()
    opened: list = []

    async def connect(url, subprotocols=None, **kwargs):
        opened.append((url, subprotocols))
        return sock

    monkeypatch.setattr(ws, "CHUNK_SIZE_MS", 1)
    monkeypatch.setattr(websockets, "connect", connect)
    wav = ws._LoadedWav(sample_rate=16000, channels=2, frames=b"\0" * 8, chunk_bytes=4)
    result = asyncio.run(
        ws._stream_one(
            1,
            "wss://x/api/v1/ws",
            wav,
            "a",
            "i",
            0,
            "",
            "me",
            call_id="bench-1",
            extra_metadata={"asrEngine": "microvm"},
            play_once=True,
        )
    )
    start, end = json.loads(sock.sent[0]), json.loads(sock.sent[-1])
    assert (start["callEvent"], start["callId"], start["asrEngine"]) == (
        "START",
        "bench-1",
        "microvm",
    )
    assert end["callEvent"] == "END"
    assert sock.sent[1:-1] == [b"\0" * 4, b"\0" * 4]
    assert result["status"] == "ok" and result["bytes_sent"] == 8
    # The tokens are offered as subprotocols, on a URL that carries none.
    assert opened == [("wss://x/api/v1/ws", ws.token_subprotocols("a", "i"))]


def test_the_cli_lists_the_benchmark_and_needs_something_to_run(tmp_path) -> None:
    runner = CliRunner()
    assert "asr-benchmark" in runner.invoke(load_command, ["--help"]).output
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")
    result = runner.invoke(
        load_command, ["asr-benchmark", "-s", "dev", "--region", "us-east-1", "--wav", str(wav)]
    )
    assert result.exit_code != 0
    assert "--bundles and/or --transcribe" in result.output


class _NotFound(Exception):
    pass


class _FakeLogs:
    class exceptions:
        ResourceNotFoundException = _NotFound

    def __init__(self, streams: dict[str, list[str]], events: list[tuple[float, str]]) -> None:
        self.streams, self.events = streams, events

    def get_paginator(self, name: str):
        logs = self

        class _Paginator:
            def paginate(self, logGroupName: str, **kwargs):
                if logGroupName not in logs.streams:
                    raise _NotFound(logGroupName)
                yield {"logStreams": [{"logStreamName": n} for n in logs.streams[logGroupName]]}

        return _Paginator()

    def get_log_events(self, **kwargs):
        if kwargs.get("nextToken"):
            return {"events": [], "nextForwardToken": kwargs["nextToken"]}
        return {
            "events": [{"timestamp": ts * 1000, "message": m} for ts, m in self.events],
            "nextForwardToken": "t1",
        }


def test_engine_logs_are_found_in_the_older_group_name_too() -> None:
    logs = _FakeLogs({"/aws/lambda-microvms/dev-asr": [f"2026/10/28[21.0]{VM}"]}, _engine_log())
    events = measure.engine_events(logs, measure.engine_log_groups("dev"), VM)
    assert len(events) == len(_engine_log())
    assert measure.engine_events(logs, measure.engine_log_groups("dev"), "microvm-other") == []


def test_a_failed_run_is_recorded_and_the_next_one_still_runs(monkeypatch, tmp_path) -> None:
    import wave as wave_mod

    path = tmp_path / "a.wav"
    with wave_mod.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0" * 6400)
    switched: list[str] = []

    def fake_switch(session, stack, bundle, run_id, bucket=None):
        switched.append(bundle)
        if bundle == "parakeet-tdt-v3-sortformer":
            raise RuntimeError("image build failed")
        return True

    class _Pool:
        def __init__(self, **kwargs) -> None:
            self.users = [type("U", (), {"email": "u", "access_token": "a", "id_token": "i"})()]

        def provision(self, **kwargs) -> None:
            pass

        def delete_synthetic_users(self, run_id) -> int:
            return 1

    class _Session:
        def __init__(self, **kwargs) -> None:
            pass

        def client(self, name, **kwargs):
            return None

    monkeypatch.setattr(bench.bundles_mod, "current_bundle", lambda cfn, stack: "orig")
    monkeypatch.setattr(bench.bundles_mod, "switch_bundle", fake_switch)
    monkeypatch.setattr(bench.boto3, "Session", _Session)
    monkeypatch.setattr(bench, "SyntheticUserPool", _Pool)
    monkeypatch.setattr(bench.measure, "resolve_rates", lambda *a: RATES)
    monkeypatch.setattr(bench.measure, "transcriber_log_group", lambda cfn, stack: "g")
    monkeypatch.setattr(
        bench,
        "_one_run",
        lambda ctx, stack, params, spec, *rest: {"label": spec.label, "engine": spec.engine},
    )
    ctx = bench.RunContext(stack_name="LMA-dev", region="us-east-1", results_dir=tmp_path)
    params = bench.AsrBenchmarkParams(
        wav_path=str(path), bundles=["parakeet-tdt-v3-sortformer", "parakeet-tdt-v3-titanet-small"]
    )
    results = bench.run(
        ctx, type("S", (), {"user_pool_id": "p", "user_pool_client_id": "c"})(), params
    )

    assert [r["label"] for r in results] == [
        "parakeet-tdt-v3-sortformer",
        "parakeet-tdt-v3-titanet-small",
    ]
    assert results[0]["error"] == "RuntimeError: image build failed"
    assert switched == ["parakeet-tdt-v3-sortformer", "parakeet-tdt-v3-titanet-small", "orig"]


def test_rows_stored_under_the_old_channel_names_are_scored_under_the_new_ones() -> None:
    reference = quality.parse_stm("m 0 a 0 1 one two\nm 1 me 0 1 three\n")
    segments = [
        quality.Segment("CALLER", "A", 0, 1, "one two"),
        quality.Segment("AGENT", "Me", 0, 1, "three"),
    ]
    scored = quality.score(segments, reference)
    assert scored["REMOTE"]["wer"] == 0.0 and scored["LOCAL"]["wer"] == 0.0
    assert set(quality.summarise(segments, None)["speakers"]) == {"REMOTE", "LOCAL"}


def test_a_run_that_falls_back_to_transcribe_is_retried_once(monkeypatch, tmp_path) -> None:
    import wave as wave_mod

    path = tmp_path / "a.wav"
    with wave_mod.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0" * 6400)
    attempts: list[int] = []

    def fake_run(*args, attempt: int = 1):
        attempts.append(attempt)
        spec = args[3]
        if attempt == 1:
            return {"label": spec.label, "engine": "microvm", "warning": bench.FELL_BACK}
        return {"label": spec.label, "engine": "microvm"}

    class _Pool:
        def __init__(self, **kwargs) -> None:
            self.users = [type("U", (), {"email": "u", "access_token": "a", "id_token": "i"})()]

        def provision(self, **kwargs) -> None:
            pass

        def delete_synthetic_users(self, run_id) -> int:
            return 1

    monkeypatch.setattr(bench.bundles_mod, "current_bundle", lambda cfn, stack: "orig")
    monkeypatch.setattr(bench.bundles_mod, "switch_bundle", lambda *a, **k: True)
    monkeypatch.setattr(
        bench.boto3, "Session", lambda **k: type("S", (), {"client": lambda self, n, **kw: None})()
    )
    monkeypatch.setattr(bench, "SyntheticUserPool", _Pool)
    monkeypatch.setattr(bench.measure, "resolve_rates", lambda *a: RATES)
    monkeypatch.setattr(bench.measure, "transcriber_log_group", lambda cfn, stack: "g")
    monkeypatch.setattr(bench, "FALLBACK_RETRY_WAIT_S", 0)
    monkeypatch.setattr(bench, "_one_run", fake_run)
    ctx = bench.RunContext(stack_name="LMA-dev", region="us-east-1", results_dir=tmp_path)
    params = bench.AsrBenchmarkParams(wav_path=str(path), bundles=["parakeet-tdt-v3-sortformer"])
    results = bench.run(
        ctx, type("S", (), {"user_pool_id": "p", "user_pool_client_id": "c"})(), params
    )

    assert attempts == [1, 2]
    assert (
        "warning" not in results[0] and results[0]["previous_attempt"]["warning"] == bench.FELL_BACK
    )
    assert (
        bench.call_id_for("r1", bench.RunSpec("b", "microvm", "b"), 2) == "asr-bench-r1-b-attempt2"
    )


def _benchmark_doubles(monkeypatch, restore_error: Exception | None = None):
    deleted: list[str] = []

    class _Pool:
        def __init__(self, **kwargs) -> None:
            self.users = [type("U", (), {"email": "u", "access_token": "a", "id_token": "i"})()]

        def provision(self, **kwargs) -> None:
            pass

        def delete_synthetic_users(self, run_id) -> int:
            deleted.append(run_id)
            return 1

    def fake_switch(session, stack, bundle, run_id, bucket=None):
        if bundle == "orig" and restore_error:
            raise restore_error
        return True

    monkeypatch.setattr(bench.bundles_mod, "current_bundle", lambda cfn, stack: "orig")
    monkeypatch.setattr(bench.bundles_mod, "switch_bundle", fake_switch)
    monkeypatch.setattr(
        bench.boto3, "Session", lambda **k: type("S", (), {"client": lambda self, n, **kw: None})()
    )
    monkeypatch.setattr(bench, "SyntheticUserPool", _Pool)
    monkeypatch.setattr(bench.measure, "resolve_rates", lambda *a: RATES)
    monkeypatch.setattr(bench.measure, "transcriber_log_group", lambda cfn, stack: "g")
    monkeypatch.setattr(
        bench, "_one_run", lambda ctx, stack, params, spec, *rest, **kw: {"label": spec.label, "engine": spec.engine}
    )
    return deleted


def _stereo(tmp_path):
    import wave as wave_mod

    path = tmp_path / "a.wav"
    with wave_mod.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0" * 6400)
    return path


def test_the_synthetic_user_is_deleted_when_the_restore_fails(monkeypatch, tmp_path) -> None:
    deleted = _benchmark_doubles(monkeypatch, restore_error=RuntimeError("stack is updating"))
    ctx = bench.RunContext(stack_name="LMA-dev", region="us-east-1", results_dir=tmp_path)
    params = bench.AsrBenchmarkParams(
        wav_path=str(_stereo(tmp_path)), bundles=["parakeet-tdt-v3-sortformer"]
    )

    with pytest.raises(bench.BundleNotRestoredError, match="SWITCH_ONLY=orig"):
        bench.run(ctx, type("S", (), {"user_pool_id": "p", "user_pool_client_id": "c"})(), params)

    assert deleted == [ctx.run_id]
    assert (ctx.results_dir / "asr-benchmark.md").exists()


def test_switch_only_switches_the_stack_and_streams_nothing(monkeypatch, tmp_path) -> None:
    switched: list[str] = []
    monkeypatch.setattr(bench.bundles_mod, "current_bundle", lambda cfn, stack: "x")
    monkeypatch.setattr(
        bench.bundles_mod,
        "switch_bundle",
        lambda session, stack, bundle, run_id, bucket=None: switched.append(bundle) or True,
    )
    monkeypatch.setattr(
        bench.boto3, "Session", lambda **k: type("S", (), {"client": lambda self, n, **kw: None})()
    )
    ctx = bench.RunContext(stack_name="LMA-dev", region="us-east-1", results_dir=tmp_path)

    assert bench.switch_only(ctx, "parakeet-tdt-v3-sortformer")
    assert switched == ["parakeet-tdt-v3-sortformer"]
    with pytest.raises(ValueError):
        bench.switch_only(ctx, "not-a-bundle")


def test_a_deployed_nested_stack_whose_template_url_cannot_be_read_is_not_switched() -> None:
    session = _FakeSession(_FakeCfn("parakeet-tdt-v3-sortformer"))
    session.cfn.nested = {"ASRMICROVMSTACK": "nested-asr-stack", "OTHERSTACK": "nested-other"}
    session.cfn.nested_templates = {"nested-asr-stack": "Resources: {}\n"}
    session.s3.objects[("lma-1234-us-east-1", "lma/0.3/asr.yaml")] = b"Resources: {}\n"

    with pytest.raises(bundles.StaleTemplatesError, match="OTHERSTACK"):
        bundles.switch_bundle(session, "LMA-dev", "parakeet-tdt-v3-titanet-small", "asrb-1")
    assert session.cfn.updates == []
    assert not any(key.startswith("asr-benchmark/") for _, key in session.s3.objects)
