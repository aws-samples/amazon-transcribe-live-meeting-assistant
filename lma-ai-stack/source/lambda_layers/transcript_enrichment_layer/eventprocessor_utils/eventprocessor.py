# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from os import getenv
from typing import TYPE_CHECKING, Dict, List, Optional

import jwt
from jwt import PyJWKClient

# The configuration layer, which every function attaching this layer also attaches.
# pylint: disable-next=import-error
from lma_channels import LOCAL, REMOTE, canonical_channel
from sentiment import ComprehendWeightedSentiment

if TYPE_CHECKING:
    from mypy_boto3_comprehend.client import ComprehendClient
    from mypy_boto3_comprehend.type_defs import DetectSentimentResponseTypeDef
else:
    ComprehendClient = object
    DetectSentimentResponseTypeDef = object

try:
    # The configuration layer, on the functions that attach it beside this one.
    # pylint: disable-next=import-error
    from lma_config import read_setting as _read_setting
except ImportError:  # pragma: no cover - every function that writes records attaches it
    _read_setting = None

try:
    # pylint: disable-next=import-error
    from lma_config import SEGMENT_EXPIRY_LIMIT_DAYS, deletion_delay_minutes
except ImportError:  # pragma: no cover - a configuration layer from before the setting
    deletion_delay_minutes = None
    SEGMENT_EXPIRY_LIMIT_DAYS = 2.0

try:
    # pylint: disable-next=import-error
    from lma_config import TRANSCRIPT_SCOPE_RAW_CONTENT, deletion_scope
except ImportError:  # pragma: no cover - a configuration layer from before the scope
    deletion_scope = None
    TRANSCRIPT_SCOPE_RAW_CONTENT = "raw_content"

# The stack parameters' values: MeetingRecordExpirationInDays and
# TranscriptionExpirationInDays. Each is the default of a Retention setting on
# the Configuration page and also its upper limit, so a record is given the
# shorter of the two (see _retention_days).
MEETING_RECORD_EXPIRATION_IN_DAYS = getenv("MEETING_RECORD_EXPIRATION_IN_DAYS", "90")
TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS = getenv("TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS", "90")

region = getenv("VITE_AWS_REGION", "us-east-1")
user_pool_id = getenv("VITE_USER_POOL_ID", "")

jwks_url = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}/.well-known/jwks.json"
jwks_client = PyJWKClient(jwks_url)

SENTIMENT_WEIGHT = dict(POSITIVE=5, NEGATIVE=-5, NEUTRAL=0, MIXED=0)

SENTIMENT_SCORE = dict(
    Positive=0,
    Negative=0,
    Neutral=0,
    Mixed=0,
)

# Get value for DynamboDB TTL field


def get_ttl(expire_in_days):
    return int((datetime.utcnow() + timedelta(days=float(expire_in_days))).timestamp())


def _retention_days(setting: str, env_var: str, parameter_value: str) -> float:
    """Days a record written now is kept: the Retention section's value, at most the parameter's.

    The section is read through the configuration layer, on its standard tier, so
    a saved change reaches records written about five minutes later. Without the
    layer, or with no table named, the parameter's value is the answer, as before.
    """
    if _read_setting is None:
        return float(parameter_value)
    try:
        days = _read_setting("retention", setting, env_var=env_var, default=float(parameter_value))
    except Exception:  # pylint: disable=broad-except -- a record is never lost over its expiry
        logging.getLogger(__name__).warning(
            "could not read the retention; using %s", env_var, exc_info=True
        )
        return float(parameter_value)
    return float(days) if days else float(parameter_value)


def get_meeting_ttl():
    return get_ttl(
        _retention_days(
            "meetingRecordExpirationInDays",
            "MEETING_RECORD_EXPIRATION_IN_DAYS",
            MEETING_RECORD_EXPIRATION_IN_DAYS,
        )
    )


def _deletes_transcripts_after_summary() -> bool:
    """Whether the Retention section deletes each transcript once it is summarized."""
    if deletion_delay_minutes is None:
        return False
    try:
        return deletion_delay_minutes() is not None
    except Exception:  # pylint: disable=broad-except -- a record is never lost over its expiry
        logging.getLogger(__name__).warning(
            "could not read the transcript deletion setting; giving the segment its usual expiry",
            exc_info=True,
        )
        return False


def _deletion_keeps_drawn_content() -> bool:
    """Whether the transcript deletion keeps what is drawn from the transcript (raw_content)."""
    if deletion_scope is None:
        return False
    try:
        return deletion_scope() == TRANSCRIPT_SCOPE_RAW_CONTENT
    except Exception:  # pylint: disable=broad-except -- the shorter expiry is the safe one
        logging.getLogger(__name__).warning(
            "could not read what the transcript deletion removes; giving the record the "
            "expiry of what it removes",
            exc_info=True,
        )
        return False


def get_transcription_ttl(limited_by_deletion: bool = True, drawn_content: bool = False):
    """The expiry of a record that follows the transcript retention.

    ``limited_by_deletion`` is for records that hold transcript text, which
    the transcript deletion removes; a record that only shares the retention
    period, such as a key frame, passes False and keeps the full period.
    ``drawn_content`` is a record drawn from the transcript that the deletion
    removes only with its ``everything`` scope, such as a chat attachment:
    with ``raw_content`` the deletion keeps it, so it keeps the full period.
    """
    days = _retention_days(
        "transcriptionExpirationInDays",
        "TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS",
        TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS,
    )
    # While transcripts are deleted after the summary, the transcript deletion
    # function removes each segment; the short expiry is what removes it if
    # that deletion never ran.
    if (
        limited_by_deletion
        and _deletes_transcripts_after_summary()
        and not (drawn_content and _deletion_keeps_drawn_content())
    ):
        days = min(days, SEGMENT_EXPIRY_LIMIT_DAYS)
    return get_ttl(days)


def get_owner_from_jwt(jwt_token):
    """
    Extract owner from JWT token with proper signature verification.

    Args:
        jwt_token: JWT access token from Cognito

    Returns:
        username from token if valid, None if token is empty/invalid

    Note:
        Always verifies JWT signature for security. Empty tokens return None
        so caller can fall back to AgentId (for Virtual Participant service calls).
    """
    # Handle empty tokens by using AgentId as fallback (for VP service calls)
    if not jwt_token or jwt_token == "":
        print("Empty JWT token, using AgentId as owner")
        return None  # Will be handled by caller to use AgentId

    try:
        # ALWAYS verify the token signature for security
        decoded_jwt = verify_cognito_token(jwt_token)

        if decoded_jwt:
            return decoded_jwt["username"]
        return None
    except Exception as e:
        print(f"JWT decode failed: {e}, using AgentId as owner")
        return None  # Will be handled by caller to use AgentId


def verify_cognito_token(token):
    try:
        # Get the signing key
        signing_key = jwks_client.get_signing_key_from_jwt(token)

        # Decode the token
        decoded_token = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}",
            options={
                "verify_exp": True,  # Verify expiration
                "verify_iss": True,  # Verify issuer
                "verify_aud": False,  # Don't verify audience as it's not present
            },
        )

        print("Token is valid:", decoded_token)
        return decoded_token
    except jwt.exceptions.InvalidTokenError as e:
        print("Token verification failed:", e)
        return None


def segment_language_code(message: Dict) -> Optional[str]:
    """The ``LanguageCode`` a producer sent on a segment, or None.

    Amazon Transcribe names a language per result only with language
    identification on; the producers pass it on as ``LanguageCode``. Anything
    that is not a non-empty string is treated as no language.
    """
    value = message.get("LanguageCode")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


#: The longest platform participant id stored on a segment
#: (lma_consent.MAX_PLATFORM_ID_LENGTH).
MAX_PLATFORM_PARTICIPANT_ID_LENGTH = 256


def segment_platform_participant_id(message: Dict) -> Optional[str]:
    """The ``PlatformParticipantId`` a Virtual Participant sent on a segment, or None.

    The meeting platform's id for the participant the row is named after, on
    the joins whose platform gives one; it links a chat consent reply to the
    row's speaker (docs/meeting-consent.md). Anything that is not a non-empty
    string of at most 256 characters is treated as no id.
    """
    value = message.get("PlatformParticipantId")
    if isinstance(value, str) and 0 < len(value.strip()) <= MAX_PLATFORM_PARTICIPANT_ID_LENGTH:
        return value.strip()
    return None


# Transform Transcript segment fields
def normalize_transcript_segments(message: Dict) -> List[Dict]:
    """Transforms Kinesis Stream Transcript Payload to addTranscript API"""

    call_id: str = None
    channel: str = None
    speaker: str = None
    segment_id: str = None
    start_time: float = None
    end_time: float = None
    transcript: str = None
    is_partial: bool = None
    sentiment: str = None
    status: str = "TRANSCRIBING"
    expires_afer = get_transcription_ttl()
    created_at = datetime.utcnow().astimezone().isoformat()
    owner: str = None
    segments = []

    transcriptEvent = message.get("TranscriptEvent", None)

    if transcriptEvent:  # Standard Transcribe streaming event in KDS
        call_id = message["CallId"]
        channel = canonical_channel(transcriptEvent["Channel"])
        segment_id = transcriptEvent["ResultId"]
        start_time = transcriptEvent["StartTime"]
        end_time = transcriptEvent["EndTime"]
        speaker = transcriptEvent.get("Speaker", None)
        if not speaker:
            speaker = "Other Participant"
        transcript = transcriptEvent["Transcript"]
        is_partial = transcriptEvent["IsPartial"]
        sentiment = None
        segments.append(
            dict(
                CallId=call_id,
                Channel=channel,
                SegmentId=segment_id,
                StartTime=start_time,
                EndTime=end_time,
                Speaker=speaker,
                Transcript=transcript,
                OriginalTranscript=transcript,
                IsPartial=is_partial,
                Sentiment=sentiment,
                Status=status,
                ExpiresAfter=expires_afer,
                CreatedAt=created_at,
            )
        )
    else:  # custom event message in KDS
        call_id = message["CallId"]
        # A producer from before 0.4.0, or one outside LMA, may still send the
        # older channel names, or only IsCaller; either is written as REMOTE/LOCAL.
        if message.get("Channel", None):
            channel = canonical_channel(message["Channel"])
        else:
            channel = REMOTE if message.get("IsCaller", True) else LOCAL

        if message.get("SegmentId", None):
            segment_id = message["SegmentId"]
        else:
            segment_id = str(uuid.uuid4())

        # Compared against None rather than tested for truth: a timestamp of 0 is
        # a real value -- the first segment of a meeting begins at 0.0 -- and
        # StartTime/EndTime are non-nullable in the schema, so leaving one unset
        # loses the segment. StartTime/EndTime still take precedence over the
        # millisecond offsets when a producer sends both.
        if message.get("BeginOffsetMillis") is not None:
            start_time = message["BeginOffsetMillis"]
        if message.get("StartTime") is not None:
            start_time = message["StartTime"]

        if message.get("EndOffsetMillis") is not None:
            end_time = message["EndOffsetMillis"]
        if message.get("EndTime") is not None:
            end_time = message["EndTime"]

        speaker = message.get("Speaker", None)
        if not speaker:
            speaker = "Other Participant"

        transcript = message["Transcript"]
        is_partial = message["IsPartial"]

        if message.get("Sentiment", None):
            sentiment = message["Sentiment"]

        if message.get("AccessToken", None):
            owner = get_owner_from_jwt(message.get("AccessToken"))

        segments.append(
            dict(
                CallId=call_id,
                Channel=channel,
                SegmentId=segment_id,
                StartTime=start_time,
                EndTime=end_time,
                Transcript=transcript,
                Speaker=speaker,
                OriginalTranscript=transcript,
                IsPartial=is_partial,
                Sentiment=sentiment,
                Status=status,
                ExpiresAfter=expires_afer,
                CreatedAt=created_at,
                Owner=owner,
                IdToken=message.get("IdToken", None),
                AccessToken=message.get("AccessToken", None),
                RefreshToken=message.get("RefreshToken", None),
            )
        )

    # The language the speech engine identified for the segment, when it named
    # one. Left out otherwise, so a segment with no language is written exactly
    # as before.
    language_code = segment_language_code(transcriptEvent or message)
    if language_code:
        for segment in segments:
            segment["LanguageCode"] = language_code

    # The platform's id for the row's participant, on a segment of speech a
    # Virtual Participant wrote. Left out otherwise, as the language is.
    platform_id = None if transcriptEvent else segment_platform_participant_id(message)
    if platform_id:
        for segment in segments:
            segment["PlatformParticipantId"] = platform_id

    return segments


async def detect_sentiment(
    text: str, COMPREHEND_CLIENT: ComprehendClient, COMPREHEND_LANGUAGE_CODE
) -> DetectSentimentResponseTypeDef:
    loop = asyncio.get_running_loop()
    sentiment_future = loop.run_in_executor(
        None,
        lambda: COMPREHEND_CLIENT.detect_sentiment(
            Text=text,
            LanguageCode=COMPREHEND_LANGUAGE_CODE,
        ),
    )
    results = await asyncio.gather(sentiment_future)
    result = results[0]
    return result


async def transform_segment_to_add_sentiment(
    message: Dict, sentiment_analysis_args: Dict
) -> Dict[str, object]:

    sentiment_label_in_message = message.get("Sentiment", None)

    sentiment = {}
    # we received sentiment label in transcript, use it.
    if sentiment_label_in_message:
        sentiment_weighted_in_message = message.get("SentimentWeighted", None)
        sentiment_score_in_message = message.get("SentimentScore", None)

        sentimentlabel: str = ""
        if sentiment_label_in_message.strip() == "":
            sentimentlabel = "NEUTRAL"
        else:
            sentimentlabel = sentiment_label_in_message

        sentiment = dict(
            Sentiment=sentimentlabel,
            SentimentScore=SENTIMENT_SCORE,
            SentimentWeighted=None,
        )

        if sentiment_weighted_in_message:
            sentiment["SentimentWeighted"] = sentiment_weighted_in_message
        elif sentimentlabel in ["POSITIVE", "NEGATIVE", "NEUTRAL"]:
            sentiment["SentimentWeighted"] = SENTIMENT_WEIGHT.get(sentimentlabel, 0)
        if sentiment_score_in_message:
            sentiment["SentimentScore"] = sentiment_score_in_message

    else:  # did not receive sentiment label, so call Comprehend to figure out sentiment
        text = message.get("OriginalTranscript", message.get("Transcript", ""))
        comprehend_client: ComprehendClient = sentiment_analysis_args.get("comprehend_client")
        comprehend_language_code = sentiment_analysis_args.get("comprehend_language_code", "en")

        sentiment_response: DetectSentimentResponseTypeDef = await detect_sentiment(
            text, comprehend_client, comprehend_language_code
        )
        # Counted for the meeting's cost estimate. A metering failure must never
        # cost the segment its sentiment, so it is contained here.
        on_request = sentiment_analysis_args.get("on_comprehend_request")
        if on_request:
            try:
                on_request(message.get("CallId"), text)
            except Exception:  # pylint: disable=broad-except
                logging.getLogger(__name__).warning(
                    "could not meter a sentiment request", exc_info=True
                )
        comprehend_weighted_sentiment = ComprehendWeightedSentiment()

        sentiment = {
            k: v for k, v in sentiment_response.items() if k in ["Sentiment", "SentimentScore"]
        }

        if sentiment:
            if sentiment.get("Sentiment") in ["POSITIVE", "NEGATIVE"]:
                sentiment["SentimentWeighted"] = (
                    comprehend_weighted_sentiment.get_weighted_sentiment_score(
                        sentiment_response=sentiment_response
                    )
                )
    transcript_segment_with_sentiment = {**message, **sentiment}
    return transcript_segment_with_sentiment
