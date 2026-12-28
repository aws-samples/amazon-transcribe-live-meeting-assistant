---
title: "Lambda Hook Functions"
deployment: [cloud]
---

# Lambda Hook Functions

## Table of Contents

- [Overview](#overview)
- [Transcript Processing Hook](#transcript-processing-hook)
  - [Registration](#registration)
  - [Processing Mode](#processing-mode)
  - [Input Event Schema](#input-event-schema)
  - [Return Value](#return-value)
  - [OriginalTranscript Field](#originaltranscript-field)
  - [Example](#example)
  - [Important Considerations](#important-considerations)
  - [Cumulative Transcript](#cumulative-transcript)
- [FetchTranscript Utility Lambda](#fetchtranscript-utility-lambda)
  - [Parameters](#parameters)
  - [Example Payload](#example-payload)
- [End-of-Call Summary Hook](#end-of-call-summary-hook)
- [Meeting Lifecycle Events](#meeting-lifecycle-events)
- [Related Documentation](#related-documentation)

## Overview

LMA provides extensibility through user-provided Lambda functions at key points in the meeting processing pipeline. These hooks allow you to customize transcript processing, integrate with external systems, and implement custom summarization logic without modifying the core LMA infrastructure.

## Transcript Processing Hook

### Registration

To enable custom transcript processing, set the **Lambda Hook Function ARN for Custom Transcript Segment Processing** CloudFormation parameter to the ARN of your Lambda function. This registers your function to be invoked for each transcript segment as it is produced.

### Processing Mode

The **Lambda Hook Function Mode Non-Partial only** parameter controls which transcript segments are sent to your hook:

- **true** (default, recommended): Only final (non-partial) transcript segments are processed. This is the recommended setting as it avoids redundant invocations for interim results.
- **false**: All transcript segments are processed, including partial (interim) results. Use this only if you need to act on partial transcriptions in real time.

### Input Event Schema

Your Lambda function receives an event with the following structure:

```json
{
  "Transcript": "My personal identifier is ABCDEF.",
  "Channel": "REMOTE",
  "TransactionId": "634b0a5d-...",
  "CallId": "888660e1-...",
  "SegmentId": "a71ca594-...",
  "StartTime": "27.42",
  "EndTime": "30.955",
  "IsPartial": false,
  "EventType": "ADD_TRANSCRIPT_SEGMENT",
  "CreatedAt": "2022-10-18T21:51:23.172Z",
  "ExpiresAfter": 1671313884
}
```

`Channel` is `REMOTE` for the meeting audio (everyone else in the meeting) and
`LOCAL` for the local side: the user's microphone, or a Virtual Participant's
voice assistant. LMA versions before 0.4.0 sent `CALLER` and `AGENT` instead,
so a hook that compares `Channel` must be updated to the new names. If a hook
returns a segment with `CALLER` or `AGENT`, LMA stores it as `REMOTE` or `LOCAL`.

### Return Value

Your function must return the same structure with fields optionally modified. The modified **Transcript** field value is what gets displayed in the UI and stored in DynamoDB.

### OriginalTranscript Field

If your function includes an **OriginalTranscript** field in the returned event, this value (not the modified Transcript) is used as input to the meeting assistant. This is useful when you want to redact PII from the displayed transcript but still allow the meeting assistant to process the original, unredacted text.

### Example

A minimal Python example that converts the displayed transcript to uppercase while preserving the original for the meeting assistant:

```python
import json

def lambda_handler(event, context):
    print(json.dumps(event))
    event["OriginalTranscript"] = event["Transcript"]
    event["Transcript"] = event["Transcript"].upper()
    return event
```

### Important Considerations

The Lambda function is called **synchronously**. If it fails or times out, the transcript segment is dropped entirely. Keep your hook functions lightweight and fast to avoid impacting the real-time transcription experience.

### Cumulative Transcript

If your hook function needs access to prior transcript context (for example, to make decisions based on the full conversation so far), use the FetchTranscript utility Lambda described below.

## FetchTranscript Utility Lambda

The FetchTranscript utility Lambda allows you to retrieve the transcript for any completed or in-progress call.

The ARN for this function is provided in the stack output **FetchTranscriptLambdaArn**.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| CallId | string | Yes | The call ID to look up |
| ProcessTranscript | bool | No | Condenses sequential speaker utterances, removes filler words (uhh, uhm), and strips HTML |
| TokenCount | int | No | Trims the transcript to this many tokens (words, punctuation, newlines) |

### Example Payload

```json
{
  "CallId": "2359fb61-...",
  "TokenCount": 1024,
  "ProcessTranscript": true
}
```

## End-of-Call Summary Hook

LMA supports custom end-of-call summarization via a Lambda function. For details on configuring the LAMBDA option for transcript summarization, see [Transcript Summarization](transcript-summarization.md).

## Meeting Lifecycle Events

The hooks above are invoked synchronously or asynchronously by LMA and are
configured with a stack parameter each. To learn that a meeting started or
ended, that its summary is stored, or that a Virtual Participant's status
changed, without configuring a hook, add a rule to the stack's meeting event bus
instead. See [Meeting Lifecycle Events](meeting-events.md).

## Related Documentation

- [Transcript Summarization](transcript-summarization.md)
- [Transcription & Translation](transcription-and-translation.md)
- [Meeting Lifecycle Events](meeting-events.md)
