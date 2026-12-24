# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Amazon Transcribe custom vocabularies LMA manages for the word "LMA".

A spoken consent reply is addressed to LMA ("LMA, I consent"), and a Virtual
Participant listening for one on Amazon Transcribe uses a custom vocabulary that
holds the acronym, one per language it listens in (docs/meeting-consent.md,
"Spoken replies"). This function owns those vocabularies:

- Invoked by the Virtual Participant with ``{"languages": ["en-US", ...]}``, it
  answers each language's vocabulary name and state, and creates the ones that
  do not exist yet. A new vocabulary is ``PENDING`` for a few minutes; the
  Virtual Participant uses a vocabulary only once it is ``READY``.
- As a CloudFormation custom resource, it creates the vocabularies for the
  stack's own language settings on create and update, so the usual language is
  ready before the first meeting, and on delete removes every vocabulary it
  created for the stack.

Each vocabulary holds one phrase, ``L.M.A.``, which is how Amazon Transcribe
writes an acronym whose letters are spoken. Amazon Transcribe no longer reads
the ``SoundsLike`` and ``IPA`` columns of a vocabulary, so the mishearings
observed for "LMA" cannot be listed as pronunciations; the consent flow reads
a few of them as "LMA" itself (``SPOKEN_LMA_MISHEARINGS`` in the Virtual
Participant's consent-matcher.ts). A language whose character set or acronym
rules refuse the phrase is reported ``UNSUPPORTED`` (or ``FAILED``), and the
Virtual Participant listens in it without a vocabulary.

Names are ``<LMA stack name>-addressee-<language code>``, so the function's IAM
policy can be limited to the stack's own vocabularies. Nothing here ever fails
a stack operation: a vocabulary is an aid to recognition, not a requirement.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

#: The only phrase: the acronym, its letters separated by periods.
PHRASE = "L.M.A."
#: A streaming language code ("en-US", "ckb-IQ").
LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}-[A-Z]{2}$")
#: The most languages one request may name (Amazon Transcribe recommends at most
#: five language options for identification).
MAX_LANGUAGES = 10
NAME_INFIX = "-addressee-"
#: Language settings that are not a language code.
IDENTIFY_MODES = ("identify-language", "identify-multiple-languages")

READY = "READY"
PENDING = "PENDING"
FAILED = "FAILED"
UNSUPPORTED = "UNSUPPORTED"


def vocabulary_name(prefix: str, language: str) -> str:
    """The name of the vocabulary for ``language``: ``<prefix>-addressee-<language>``."""
    return f"{prefix}{NAME_INFIX}{language}"


def valid_languages(languages: object) -> list[str]:
    """The distinct valid language codes in ``languages``, in order, at most MAX_LANGUAGES."""
    if not isinstance(languages, list):
        return []
    seen: list[str] = []
    for language in languages:
        if isinstance(language, str) and LANGUAGE_CODE.match(language) and language not in seen:
            seen.append(language)
    return seen[:MAX_LANGUAGES]


def stack_languages(language_code: str, language_options: str) -> list[str]:
    """The languages a stack's Transcribe settings stream in.

    The language code itself, or with language identification each of the
    language options.
    """
    if (language_code or "").strip() in IDENTIFY_MODES:
        return valid_languages([code.strip() for code in (language_options or "").split(",")])
    return valid_languages([(language_code or "").strip()])


def _error_code(error: Exception) -> str:
    return str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))


def _is_missing(error: Exception) -> bool:
    # GetVocabulary answers a name that does not exist with BadRequestException.
    return _error_code(error) in ("BadRequestException", "NotFoundException") and "found" in str(
        error
    )


def ensure(transcribe, prefix: str, languages: list[str], stack_name: str = "") -> dict:
    """Each language's vocabulary name and state, creating the missing ones.

    The state is Amazon Transcribe's (``READY``, ``PENDING``, ``FAILED``), or
    ``UNSUPPORTED`` when the vocabulary could not be created for that language.
    A language that could not be checked at all is left out.
    """
    states: dict[str, dict] = {}
    for language in languages:
        name = vocabulary_name(prefix, language)
        try:
            state = transcribe.get_vocabulary(VocabularyName=name)["VocabularyState"]
        except Exception as error:  # pylint: disable=broad-exception-caught
            if not _is_missing(error):
                logger.warning("could not read vocabulary %s: %s", name, error)
                continue
            state = _create(transcribe, name, language, stack_name)
        if state:
            states[language] = {"name": name, "state": state}
    return states


def _create(transcribe, name: str, language: str, stack_name: str) -> str:
    request = {"VocabularyName": name, "LanguageCode": language, "Phrases": [PHRASE]}
    if stack_name:
        request["Tags"] = [{"Key": "lma:stack-name", "Value": stack_name}]
    try:
        state = transcribe.create_vocabulary(**request).get("VocabularyState", PENDING)
        logger.info("created vocabulary %s (%s)", name, state)
        return state
    except Exception as error:  # pylint: disable=broad-exception-caught
        code = _error_code(error)
        if code == "ConflictException":
            # Created by a concurrent request a moment ago.
            return PENDING
        if code == "BadRequestException":
            # Typically a language whose rules refuse the phrase.
            logger.info("vocabulary %s cannot be created for %s: %s", name, language, error)
            return UNSUPPORTED
        logger.warning("could not create vocabulary %s: %s", name, error)
        return ""


def sweep(transcribe, prefix: str) -> list[str]:
    """Deletes every vocabulary this function named for the stack; answers their names."""
    stem = f"{prefix}{NAME_INFIX}"
    names: list[str] = []
    token = None
    while True:
        request = {"NameContains": stem, "MaxResults": 100}
        if token:
            request["NextToken"] = token
        page = transcribe.list_vocabularies(**request)
        names += [
            item["VocabularyName"]
            for item in page.get("Vocabularies", [])
            if item.get("VocabularyName", "").startswith(stem)
        ]
        token = page.get("NextToken")
        if not token:
            break
    deleted = []
    for name in names:
        try:
            transcribe.delete_vocabulary(VocabularyName=name)
            deleted.append(name)
        except Exception as error:  # pylint: disable=broad-exception-caught
            logger.warning("could not delete vocabulary %s: %s", name, error)
    return deleted


def _send_response(event: dict, context, reason: str) -> None:
    """Report SUCCESS to CloudFormation (cfnresponse is only injected into inline code)."""
    body = json.dumps(
        {
            "Status": "SUCCESS",
            "Reason": reason[:1000],
            "PhysicalResourceId": str(
                event.get("PhysicalResourceId")
                or getattr(context, "log_stream_name", None)
                or "addressee-vocabularies"
            ),
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "NoEcho": False,
            "Data": {},
        }
    ).encode()
    request = urllib.request.Request(
        event["ResponseURL"],
        data=body,
        method="PUT",
        headers={"Content-Type": "", "Content-Length": str(len(body))},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 - CloudFormation's pre-signed https URL
        logger.info("reported SUCCESS to CloudFormation (HTTP %s)", response.status)


def _client():
    import boto3  # pylint: disable=import-outside-toplevel

    return boto3.client("transcribe")


def lambda_handler(event: dict, context, transcribe=None):
    """A Virtual Participant's request, or a CloudFormation custom resource event."""
    prefix = os.environ["VOCABULARY_PREFIX"]
    stack_name = os.environ.get("LMA_STACK_NAME", "")
    if "RequestType" not in event:
        languages = valid_languages(event.get("languages"))
        return {"vocabularies": ensure(transcribe or _client(), prefix, languages, stack_name)}

    logger.info("event: %s", json.dumps({k: v for k, v in event.items() if k != "ResponseURL"}))
    properties = event.get("ResourceProperties") or {}
    try:
        client = transcribe or _client()
        if event["RequestType"] == "Delete":
            reason = f"deleted {len(sweep(client, prefix))} vocabulary(ies)"
        else:
            languages = stack_languages(
                str(properties.get("LanguageCode", "")), str(properties.get("LanguageOptions", ""))
            )
            states = ensure(client, prefix, languages, stack_name)
            reason = ", ".join(f"{lang} {value['state']}" for lang, value in states.items()) or (
                "no language to prepare"
            )
        logger.info(reason)
    except Exception as error:  # pylint: disable=broad-exception-caught
        # Housekeeping and an aid to recognition: never a reason to fail the stack.
        reason = f"skipped: {error}"
        logger.warning(reason, exc_info=True)
    try:
        _send_response(event, context, reason)
    except (urllib.error.URLError, KeyError) as error:
        logger.error("could not report to CloudFormation: %s", error)
        raise
    return None
