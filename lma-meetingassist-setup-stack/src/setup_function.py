# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

#
import boto3
from botocore.config import Config
import cfnresponse
import json
import os
import time

AWS_REGION = os.environ['AWS_REGION']
aws_account_id = ''
aws_partition = 'aws'

#: Attempts, and seconds between them, to set the meeting assistant's layers
#: while another change to the function is applying.
LAYER_UPDATE_ATTEMPTS = 6
LAYER_UPDATE_RETRY_SECONDS = 5
#: Each wait for the function to apply a change: at most one minute, so the
#: waits and retries together (at most about 450 seconds) leave the function
#: time to respond within its 900-second timeout.
LAYER_WAIT = {"Delay": 5, "MaxAttempts": 12}

cf = boto3.client('cloudformation')
# Standard retries ride out a throttled call, which would otherwise fail the
# setup resource and with it the stack update.
lam = boto3.client('lambda', config=Config(retries={'mode': 'standard', 'max_attempts': 10}))


def getStackResource(stackName, logicaResourceId):
    print(f"LogicalResourceId={logicaResourceId}")
    physicalResourceId = cf.describe_stack_resource(
        StackName=stackName,
        LogicalResourceId=logicaResourceId
    )["StackResourceDetail"]["PhysicalResourceId"]
    print(f"PhysicalResourceId={physicalResourceId}")
    return (physicalResourceId)


def queryKnowledgeBaseResolverFunctionName(props):
    """The transcript knowledge base query function's name.

    The function is in the AI stack's Lambda resolvers nested stack, whose
    output lma-main.yaml always passes in. The name is empty only when this
    template is deployed outside lma-main.yaml without the parameter; the
    function is then looked up in the AI stack by its logical ID.
    """
    name = props.get("QueryKnowledgeBaseResolverFunction", "")
    if name:
        print(f"QueryKnowledgeBaseResolverFunction={name}")
        return name
    return getStackResource(props["AISTACK"], "QueryKnowledgeBaseResolverFunction")


def configureStrandsMode(props):
    """Configure AsyncAgentAssistOrchestrator for STRANDS mode"""
    print("Configuring STRANDS mode - updating AsyncAgentAssistOrchestrator with STRANDS Lambda ARN")
    
    if "StrandsMeetingAssistFunction" in props:
        strands_function_name = props["StrandsMeetingAssistFunction"]
        print(f"Using STRANDS Lambda function name from parameter: {strands_function_name}")
        
        # Get the full ARN for the function
        try:
            response = lam.get_function(FunctionName=strands_function_name)
            strands_function_arn = response['Configuration']['FunctionArn']
            print(f"Found STRANDS Lambda ARN: {strands_function_arn}")
            
            # Update AsyncAgentAssistOrchestrator with the STRANDS Lambda ARN
            asyncAgentAssistOrchestratorFunction = getStackResource(
                props["AISTACK"], "AsyncAgentAssistOrchestrator")
            response = lam.get_function_configuration(
                FunctionName=asyncAgentAssistOrchestratorFunction)
            envVars = response["Environment"]["Variables"]
            envVars["LAMBDA_AGENT_ASSIST_FUNCTION_ARN"] = strands_function_arn
            
            # Add Transcript KB ID if available
            kbId = props.get("TranscriptBedrockKnowledgeBaseId", "")
            if kbId:
                print(f"Setting Transcript KB_ID: {kbId}")
            
            response = lam.update_function_configuration(
                FunctionName=asyncAgentAssistOrchestratorFunction,
                Environment={"Variables": envVars}
            )
            print("Updated AsyncAgentAssistOrchestrator with STRANDS Lambda ARN")

            # Update QueryKnowledgeBaseResolverFunction with Transcript KB ID
            queryKnowledgeBaseResolverFunction = queryKnowledgeBaseResolverFunctionName(props)
            response = lam.get_function_configuration(
                FunctionName=queryKnowledgeBaseResolverFunction)
            envVars = response["Environment"]["Variables"]
            envVars["KB_ID"] = kbId if kbId else "Transcript KnowledgeBase is not enabled"
            response = lam.update_function_configuration(
                FunctionName=queryKnowledgeBaseResolverFunction,
                Environment={"Variables": envVars}
            )
            print(f"Updated QueryKnowledgeBaseResolverFunction Environment variable to add Transcript KB_ID: {kbId}")
            
        except Exception as e:
            print(f"Error configuring STRANDS mode: {e}")
            raise e
    else:
        raise ValueError("StrandsMeetingAssistFunction parameter not found - STRANDS mode requires the Strands function")


def ensureMeetingAssistLayers(props):
    """Give the meeting assistant exactly the layers its template lists.

    CloudFormation sets the function's layers only when the template's list
    changes. An MCP layer build of an earlier release could replace them with the
    MCP layer alone, and an update that leaves the template's list unchanged then
    leaves the function that way. This runs whenever the setup resource does,
    which includes every change to the list it is given (the same list as the
    function's) and the update that adds it, and sets the function's layers to
    it if they differ. The list already includes the
    MCP servers layer the AI stack records, so an installed layer is kept.
    """
    expected = [arn for arn in props.get("StrandsMeetingAssistLayers") or [] if arn]
    name = props.get("StrandsMeetingAssistFunction")
    if not expected or not name:
        return
    lam.get_waiter("function_updated_v2").wait(FunctionName=name, WaiterConfig=LAYER_WAIT)
    current = [layer["Arn"] for layer in lam.get_function_configuration(FunctionName=name).get("Layers", [])]
    if current == expected:
        print(f"{name} has the layers its template lists")
        return
    print(f"Setting the layers of {name} from {current} to {expected}")
    # An MCP layer build an admin started can change the function at the same
    # moment; Lambda then refuses this change until that one has applied.
    for attempt in range(1, LAYER_UPDATE_ATTEMPTS + 1):
        try:
            lam.update_function_configuration(FunctionName=name, Layers=expected)
            break
        except lam.exceptions.ResourceConflictException:
            if attempt == LAYER_UPDATE_ATTEMPTS:
                raise
            print(f"{name} is applying another change; trying again")
            time.sleep(LAYER_UPDATE_RETRY_SECONDS)
            lam.get_waiter("function_updated_v2").wait(FunctionName=name, WaiterConfig=LAYER_WAIT)
    lam.get_waiter("function_updated_v2").wait(FunctionName=name, WaiterConfig=LAYER_WAIT)


def handler(event, context):
    global aws_account_id
    global aws_partition
    aws_account_id = context.invoked_function_arn.split(":")[4]
    aws_partition = context.invoked_function_arn.split(":")[1]
    print(json.dumps(event))
    status = cfnresponse.SUCCESS
    reason = "Success"
    responseData = {}
    responseData['Data'] = "Success"
    if event['RequestType'] != 'Delete':
        props = event["ResourceProperties"]
        try:
            configureStrandsMode(props)
            ensureMeetingAssistLayers(props)
        except Exception as e:
            print(e)
            reason = f"Exception thrown: {e}"
            status = cfnresponse.FAILED
    cfnresponse.send(event, context, status, responseData, reason=reason)
