# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Have a Lambda function read the deployment's settings afresh, for a test that just changed them.

A section on the standard cache tier (lma_config.sections) is reused for up to
five minutes by each warm execution environment, so a test that changes one
and then needs a function to act on it would otherwise wait those five
minutes out. Updating the function's configuration makes Lambda start new
execution environments for the next invocations, and a new environment has
an empty cache: it reads the settings as they are now.

The update sets one environment variable, ``LMA_CONFIG_REFRESHED_AT`` (the
function never reads it), and ``clear`` removes it again, which is itself an
update and so a second refresh: call it after the test puts the settings back,
so the functions stop answering from the test's values at once too. A stack
update replaces the function's environment with the template's, which removes
the variable as well.

Every failure is reported as ``False`` and nothing else: the caller keeps the
wait it had, bounded as before, so a refresh that could not be made (no
permission, a deployment in progress) makes a test slower, never wrong.

    refresh(stack, "CallEventProcessorFunction")
    ...
    refresh(stack, "CallEventProcessorFunction", clear=True)
"""

from __future__ import annotations

import os
import time
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

VARIABLE = "LMA_CONFIG_REFRESHED_AT"
#: Set to 0 to make no refresh and wait settings out as a deployment would.
SWITCH = "LMA_TEST_REFRESH_CONFIG_READERS"
UPDATE_WAIT_SECONDS = 120


def enabled() -> bool:
    return os.environ.get(SWITCH, "1") not in ("0", "false", "")


def _ai_stack_resource(stack: Any, logical_id: str) -> str:
    cfn = stack.session.client("cloudformation")
    ai_stack = cfn.describe_stack_resource(StackName=stack.name, LogicalResourceId="AISTACK")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    return cfn.describe_stack_resource(StackName=ai_stack, LogicalResourceId=logical_id)[
        "StackResourceDetail"
    ]["PhysicalResourceId"]


def environment_after(variables: dict, *, clear: bool, stamp: str) -> dict:
    """The function's environment variables with the marker set, or removed."""
    updated = dict(variables)
    if clear:
        updated.pop(VARIABLE, None)
    else:
        updated[VARIABLE] = stamp
    return updated


def refresh(stack: Any, *logical_ids: str, clear: bool = False) -> bool:
    """Make each named function of the AI stack read the settings afresh; True when all did.

    ``logical_ids`` are the functions' logical ids in the AI nested stack, for
    example ``CallEventProcessorFunction``.
    """
    if not enabled():
        return False
    lam = stack.session.client("lambda")
    stamp = str(int(time.time()))
    done = True
    for logical_id in logical_ids:
        try:
            name = _ai_stack_resource(stack, logical_id)
            config = lam.get_function_configuration(FunctionName=name)
            variables = (config.get("Environment") or {}).get("Variables") or {}
            if clear and VARIABLE not in variables:
                continue
            lam.update_function_configuration(
                FunctionName=name,
                Environment={"Variables": environment_after(variables, clear=clear, stamp=stamp)},
                RevisionId=config["RevisionId"],
            )
            lam.get_waiter("function_updated_v2").wait(
                FunctionName=name,
                WaiterConfig={"Delay": 2, "MaxAttempts": UPDATE_WAIT_SECONDS // 2},
            )
            print(f"configuration readers: {logical_id} {'restored' if clear else 'refreshed'}")
        except (BotoCoreError, ClientError, WaiterError, KeyError) as error:
            # Any failure only costs the wait this would have saved.
            print(f"configuration readers: could not refresh {logical_id} ({error}); waiting instead")
            done = False
    return done
