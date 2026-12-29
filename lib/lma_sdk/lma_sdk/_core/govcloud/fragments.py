# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Resources the GovCloud transform adds, as CloudFormation YAML.

Each fragment replaces something GovCloud does not offer:

* :data:`WEB_UI_PROXY` serves the web UI from its S3 bucket on the existing
  REST API's ``prod`` stage, in place of the CloudFront distribution. It is
  adapted from the IDP accelerator's API Gateway hosting
  (``nested/api-resolvers/template.yaml``, "Web UI S3 proxy"), with LMA's
  Content-Security-Policy and response headers, which the distribution's
  response headers policy sends in a commercial Region.
* :data:`OPENSEARCH_KNOWLEDGE_BASE` stores a knowledge base's vectors in an
  Amazon OpenSearch Serverless collection, in place of the S3 Vectors bucket
  and index, adapted from IDP's ``nested/bedrockkb/template.yaml``.

They are written in the short form, as the templates are, and loaded with
:func:`.cfn_yaml.loads`.
"""

from __future__ import annotations

from typing import Any, Dict

from lma_sdk._core.govcloud import cfn_yaml

#: The response headers every web UI response carries, as API Gateway
#: response-parameter mappings: a single-quoted string is a static value, and
#: API Gateway strips only the outer pair of quotes (so the CSP's own quoted
#: keywords pass through as written).
_UI_HEADERS = """
method.response.header.Content-Security-Policy: !Sub "'${WebUIContentSecurityPolicy}'"
method.response.header.Strict-Transport-Security: "'max-age=31536000; includeSubDomains'"
method.response.header.X-Content-Type-Options: "'nosniff'"
method.response.header.Referrer-Policy: "'strict-origin-when-cross-origin'"
method.response.header.Permissions-Policy: "'camera=(self), microphone=(self), display-capture=(self), geolocation=(), payment=(), usb=(), serial=(), hid=(), bluetooth=(), midi=()'"
method.response.header.Cross-Origin-Resource-Policy: "'same-origin'"
method.response.header.X-Frame-Options: !If [HasWebUIFrameOptions, !Sub "'${WebUIFrameOptions}'", !Ref AWS::NoValue]
"""


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(
        pad + line if line else line for line in text.strip("\n").splitlines()
    )


def _header_declarations(spaces: int, extra: tuple = ()) -> str:
    names = [line.split(":", 1)[0] for line in _UI_HEADERS.strip().splitlines()] + list(
        extra
    )
    return "\n".join(" " * spaces + f"{name}: true" for name in names)


WEB_UI_PROXY_PARAMETERS = """
WebUIBucketName:
  Type: String
  Description: The web UI's bucket, which the REST API's prod stage serves the web UI from.
WebUIContentSecurityPolicy:
  Type: String
  Description: The Content-Security-Policy the web UI is served with.
WebUIFrameOptions:
  Type: String
  Default: ""
  AllowedValues: ["", "DENY"]
  Description: >-
    The X-Frame-Options header the web UI is served with: DENY, or empty when
    AllowedEmbedOrigins lets other origins frame the app (frame-ancestors in the
    Content-Security-Policy then decides).
"""

WEB_UI_PROXY_CONDITIONS = """
HasWebUIFrameOptions: !Not [!Equals [!Ref WebUIFrameOptions, ""]]
"""

# The integration responses of an S3 read. A missing key is a 403 from S3 (the
# role has no s3:ListBucket), answered as a fixed 404 so that S3's error
# document, which describes the signed request, does not reach the browser.
# ContentHandling CONVERT_TO_TEXT on the error responses is what lets the fixed
# body replace S3's: the API declares every media type binary.
_ERROR_RESPONSES = """
- StatusCode: "404"
  SelectionPattern: "4\\\\d{2}"
  ContentHandling: CONVERT_TO_TEXT
  ResponseTemplates:
    application/json: "Not Found"
    application/xml: "Not Found"
    text/html: "Not Found"
    text/plain: "Not Found"
  ResponseParameters:
    method.response.header.Content-Type: "'text/plain; charset=utf-8'"
%(headers)s
- StatusCode: "500"
  SelectionPattern: "5\\\\d{2}"
  ContentHandling: CONVERT_TO_TEXT
  ResponseTemplates:
    application/json: "Internal Server Error"
    application/xml: "Internal Server Error"
    text/html: "Internal Server Error"
    text/plain: "Internal Server Error"
  ResponseParameters:
    method.response.header.Content-Type: "'text/plain; charset=utf-8'"
%(headers)s
"""

_METHOD_RESPONSES = """
- StatusCode: "200"
  ResponseParameters:
    method.response.header.Content-Type: true
    method.response.header.Cache-Control: true
%(declared)s
- StatusCode: "404"
  ResponseParameters:
    method.response.header.Content-Type: true
%(declared)s
- StatusCode: "500"
  ResponseParameters:
    method.response.header.Content-Type: true
%(declared)s
"""


def _s3_get_method(resource_id: str, key: str, request_parameters: str) -> str:
    headers = _indent(_UI_HEADERS, 4)
    errors = _ERROR_RESPONSES % {"headers": headers}
    responses = _METHOD_RESPONSES % {"declared": _header_declarations(4)}
    return f"""
Type: AWS::ApiGateway::Method
Properties:
  RestApiId: !Ref RestApiId
  ResourceId: {resource_id}
  HttpMethod: GET
  # The web UI's files are public by design: the app signs in with Cognito
  # after it loads, and every API call is authorized on its own.
  AuthorizationType: NONE
{_indent(request_parameters, 2)}
  Integration:
    Type: AWS
    IntegrationHttpMethod: GET
    Credentials: !GetAtt WebUIProxyRole.Arn
    Uri: !Sub "arn:${{AWS::Partition}}:apigateway:${{AWS::Region}}:s3:path/${{WebUIBucketName}}/{key}"
    PassthroughBehavior: WHEN_NO_MATCH
    IntegrationResponses:
      - StatusCode: "200"
        # The object's bytes as stored: the API declares every media type
        # binary, so images, fonts and the zipped downloads pass through intact.
        ContentHandling: CONVERT_TO_BINARY
        ResponseParameters:
          method.response.header.Content-Type: integration.response.header.Content-Type
          # The deployer writes no-cache on index.html and runtime-config.json.
          method.response.header.Cache-Control: integration.response.header.Cache-Control
{_indent(_UI_HEADERS, 10)}
{_indent(errors, 6)}
  MethodResponses:
{_indent(responses, 4)}
"""


def web_ui_proxy_resources() -> Dict[str, Any]:
    """The web UI on the REST API: a role, ``GET /`` and ``GET /{proxy+}``."""
    text = f"""
WebUIProxyRole:
  Type: AWS::IAM::Role
  Properties:
    AssumeRolePolicyDocument:
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal:
            Service: !Sub "apigateway.${{AWS::URLSuffix}}"
          Action: sts:AssumeRole
          # No aws:SourceAccount condition: API Gateway does not set it when it
          # assumes an integration's credentials role (measured by the IDP
          # accelerator: every request then fails to assume the role). The role
          # can only read objects of the web UI's bucket.
    PermissionsBoundary: !If [HasPermissionsBoundary, !Ref PermissionsBoundaryArn, !Ref AWS::NoValue]
    Policies:
      - PolicyName: ReadWebUI
        PolicyDocument:
          Version: "2012-10-17"
          Statement:
            - Effect: Allow
              Action: s3:GetObject
              Resource: !Sub "arn:${{AWS::Partition}}:s3:::${{WebUIBucketName}}/*"
WebUIRootMethod:
{_indent(_s3_get_method("!Ref RestApiRootResourceId", "index.html", ""), 2)}
WebUIProxyResource:
  Type: AWS::ApiGateway::Resource
  Properties:
    RestApiId: !Ref RestApiId
    ParentId: !Ref RestApiRootResourceId
    PathPart: "{{proxy+}}"
WebUIProxyMethod:
{
        _indent(
            _s3_get_method(
                "!Ref WebUIProxyResource",
                "{proxy}",
                '''
RequestParameters:
  method.request.path.proxy: true
''',
            ),
            2,
        )
    }
"""
    resources = cfn_yaml.loads(text)
    # The proxy method maps the path into the S3 key.
    resources["WebUIProxyMethod"]["Properties"]["Integration"]["RequestParameters"] = {
        "integration.request.path.proxy": "method.request.path.proxy"
    }
    return resources


def web_ui_proxy_parameters() -> Dict[str, Any]:
    return cfn_yaml.loads(WEB_UI_PROXY_PARAMETERS)


def web_ui_proxy_conditions() -> Dict[str, Any]:
    return cfn_yaml.loads(WEB_UI_PROXY_CONDITIONS)


# ──────────────────────────────────────────────────────────────
# Knowledge base on OpenSearch Serverless
# ──────────────────────────────────────────────────────────────

#: The vector index's name and field names, which the knowledge base's storage
#: configuration and the index the custom resource creates must agree on.
OSS_INDEX_NAME = "lma-kb-index"
OSS_VECTOR_FIELD = "bedrock-knowledge-base-default-vector"
OSS_TEXT_FIELD = "AMAZON_BEDROCK_TEXT_CHUNK"
OSS_METADATA_FIELD = "AMAZON_BEDROCK_METADATA"

#: Creates (and on delete removes) the vector index in the collection. Signed
#: HTTP with botocore, so the function needs no package beyond the runtime's:
#: the data access policy that admits this role takes up to a minute to apply,
#: so a 403 is retried.
OSS_INDEX_FUNCTION_CODE = r"""
import hashlib
import json
import time
import urllib.error
import urllib.request

import boto3
import cfnresponse
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

MAPPING = {
    "settings": {"index": {"knn": True, "knn.algo_param.ef_search": 512}},
    "mappings": {
        "properties": {
            "%(vector)s": {
                "type": "knn_vector",
                "dimension": 1024,
                "method": {"name": "hnsw", "engine": "faiss", "space_type": "l2",
                           "parameters": {"ef_construction": 512, "m": 16}},
            },
            "%(text)s": {"type": "text"},
            "%(metadata)s": {"type": "text", "index": False},
        }
    },
}


def signed(method, url, body=None):
    session = boto3.Session()
    # OpenSearch Serverless requires the payload's hash among the signed headers.
    headers = {"Content-Type": "application/json",
               "X-Amz-Content-SHA256": hashlib.sha256(body or b"").hexdigest()}
    request = AWSRequest(method=method, url=url, data=body, headers=headers)
    SigV4Auth(session.get_credentials(), "aoss", session.region_name).add_auth(request)
    prepared = urllib.request.Request(url, data=body, method=method,
                                      headers=dict(request.headers.items()))
    with urllib.request.urlopen(prepared, timeout=30) as response:
        return response.status


def handler(event, context):
    props = event["ResourceProperties"]
    url = props["CollectionEndpoint"].rstrip("/") + "/" + props["IndexName"]
    physical_id = props["IndexName"]
    try:
        if event["RequestType"] == "Create":
            body = json.dumps(MAPPING).encode()
            for attempt in range(30):
                try:
                    signed("PUT", url, body)
                    break
                except urllib.error.HTTPError as error:
                    if error.code == 400 and b"resource_already_exists" in error.read():
                        break
                    if error.code != 403 or attempt == 29:
                        raise
                    time.sleep(10)
            # The index takes a few seconds before the knowledge base can use it.
            time.sleep(30)
        elif event["RequestType"] == "Delete":
            try:
                signed("DELETE", url)
            except urllib.error.HTTPError as error:
                print(f"index delete answered {error.code}; leaving it to the collection's deletion")
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {}, physicalResourceId=physical_id)
    except Exception as error:  # pylint: disable=broad-except
        print(f"Error: {type(error).__name__}: {error}")
        cfnresponse.send(event, context, cfnresponse.FAILED, {}, physicalResourceId=physical_id,
                         reason=f"{type(error).__name__}: {error}")
""" % {
    "vector": OSS_VECTOR_FIELD,
    "text": OSS_TEXT_FIELD,
    "metadata": OSS_METADATA_FIELD,
}


def opensearch_knowledge_base_resources() -> Dict[str, Any]:
    """The collection, its three policies, and the function that creates the index.

    The collection's name is derived from the stack id: it must be 3-32
    lowercase characters, and two knowledge bases of one deployment (the
    meeting assistant's and the transcripts') each need their own.
    """
    text = """
OSSCollection:
  Type: AWS::OpenSearchServerless::Collection
  DependsOn:
    - OSSEncryptionPolicy
  Properties:
    Name: !Sub
      - "lma-kb-${Id}"
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
    Type: VECTORSEARCH
    Description: !Sub "Vectors of the ${AWS::StackName} knowledge base"
OSSEncryptionPolicy:
  Type: AWS::OpenSearchServerless::SecurityPolicy
  Properties:
    Name: !Sub
      - "lma-kb-${Id}"
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
    Type: encryption
    Description: Encryption of the knowledge base collection
    Policy: !Sub
      - '{"Rules":[{"ResourceType":"collection","Resource":["collection/lma-kb-${Id}"]}],"AWSOwnedKey":true}'
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
OSSNetworkPolicy:
  Type: AWS::OpenSearchServerless::SecurityPolicy
  DependsOn:
    - OSSEncryptionPolicy
  Properties:
    Name: !Sub
      - "lma-kb-${Id}"
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
    Type: network
    Description: Network access to the knowledge base collection
    # Amazon Bedrock reaches the collection over its public endpoint; every
    # request is still signed and checked against the data access policy below.
    Policy: !Sub
      - '[{"Rules":[{"ResourceType":"collection","Resource":["collection/lma-kb-${Id}"]}],"AllowFromPublic":true}]'
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
OSSDataAccessPolicy:
  Type: AWS::OpenSearchServerless::AccessPolicy
  DependsOn:
    - OSSNetworkPolicy
  Properties:
    Name: !Sub
      - "lma-kb-${Id}"
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
    Type: data
    Description: The knowledge base's and the index function's access to the collection
    Policy: !Sub
      - '[{"Rules":[{"ResourceType":"collection","Resource":["collection/lma-kb-${Id}"],"Permission":["aoss:CreateCollectionItems","aoss:UpdateCollectionItems","aoss:DescribeCollectionItems"]},{"ResourceType":"index","Resource":["index/lma-kb-${Id}/*"],"Permission":["aoss:CreateIndex","aoss:DescribeIndex","aoss:ReadDocument","aoss:WriteDocument","aoss:UpdateIndex","aoss:DeleteIndex"]}],"Principal":["${ServiceRole}","${IndexRole}"]}]'
      - Id: !Select [0, !Split ["-", !Select [2, !Split ["/", !Ref AWS::StackId]]]]
        ServiceRole: !GetAtt KnowledgeBaseServiceRole.Arn
        IndexRole: !GetAtt OSSIndexFunctionRole.Arn
OSSIndexFunctionRole:
  Type: AWS::IAM::Role
  Properties:
    AssumeRolePolicyDocument:
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal:
            Service: lambda.amazonaws.com
          Action: sts:AssumeRole
    PermissionsBoundary: !If [HasPermissionsBoundary, !Ref PermissionsBoundaryArn, !Ref AWS::NoValue]
    Policies:
      - PolicyName: FunctionLogGroup
        PolicyDocument:
          Version: "2012-10-17"
          Statement:
            - Effect: Allow
              Action:
                - logs:CreateLogStream
                - logs:PutLogEvents
              Resource: !GetAtt OSSIndexFunctionLogGroup.Arn
      # Data-plane requests to this collection only; the data access policy
      # above says what they may do.
      - PolicyName: CollectionDataAccess
        PolicyDocument:
          Version: "2012-10-17"
          Statement:
            - Effect: Allow
              Action: aoss:APIAccessAll
              Resource: !GetAtt OSSCollection.Arn
OSSIndexFunctionLogGroup:
  Type: AWS::Logs::LogGroup
  Properties:
    LogGroupName: !Sub "/${AWS::StackName}/lambda/OSSIndexFunction"
    RetentionInDays: !Ref CloudWatchLogsExpirationInDays
    KmsKeyId: !If [HasEncryptionKey, !Ref CustomerManagedEncryptionKeyArn, !Ref "AWS::NoValue"]
OSSIndexFunction:
  Type: AWS::Lambda::Function
  DependsOn:
    - OSSIndexFunctionLogGroup
  Properties:
    Description: Creates the knowledge base's vector index in its OpenSearch Serverless collection.
    Handler: index.handler
    Runtime: python3.12
    Timeout: 600
    MemorySize: 256
    Role: !GetAtt OSSIndexFunctionRole.Arn
    LoggingConfig:
      LogGroup: !Ref OSSIndexFunctionLogGroup
    TracingConfig:
      Mode: Active
    Code:
      ZipFile: CODE
OSSIndex:
  Type: Custom::LmaOpenSearchIndex
  DependsOn:
    - OSSDataAccessPolicy
  Properties:
    ServiceToken: !GetAtt OSSIndexFunction.Arn
    CollectionEndpoint: !GetAtt OSSCollection.CollectionEndpoint
    IndexName: INDEX
"""
    resources = cfn_yaml.loads(text)
    resources["OSSIndexFunction"]["Properties"]["Code"]["ZipFile"] = (
        OSS_INDEX_FUNCTION_CODE.lstrip("\n")
    )
    resources["OSSIndex"]["Properties"]["IndexName"] = OSS_INDEX_NAME
    return resources


def opensearch_storage_configuration() -> Dict[str, Any]:
    return {
        "Type": "OPENSEARCH_SERVERLESS",
        "OpensearchServerlessConfiguration": {
            "CollectionArn": {"Fn::GetAtt": ["OSSCollection", "Arn"]},
            "VectorIndexName": OSS_INDEX_NAME,
            "FieldMapping": {
                "VectorField": OSS_VECTOR_FIELD,
                "TextField": OSS_TEXT_FIELD,
                "MetadataField": OSS_METADATA_FIELD,
            },
        },
    }


# ──────────────────────────────────────────────────────────────
# The Virtual Participant's live view key
# ──────────────────────────────────────────────────────────────

#: The key function's code: one participant's live view key, HMAC-SHA256 of the
#: participant id under the deployment's signing secret. It must derive exactly
#: what the token minter's ``participant_key`` does
#: (lma-ai-stack/source/lambda_functions/vnc_edge_token/index.py); a test holds
#: the two together.
VNC_VIEWER_KEY_FUNCTION_CODE = '''
import hashlib
import hmac
import os

import boto3

PARTICIPANT_KEY_CONTEXT = "lma-vnc-viewer-key/v1/"

_secret = []


def participant_key(secret, vp_id):
    return hmac.new(
        secret.encode("utf-8"),
        (PARTICIPANT_KEY_CONTEXT + vp_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def handler(event, context):
    """Return {"key": <hex>} for event["virtualParticipantId"]; {"key": ""} without one.

    Neither the key nor the secret is logged.
    """
    vp_id = (event or {}).get("virtualParticipantId") if isinstance(event, dict) else None
    secret_arn = os.environ.get("SIGNING_SECRET_ARN", "")
    if not isinstance(vp_id, str) or not vp_id or not secret_arn:
        return {"key": ""}
    if not _secret:
        response = boto3.client("secretsmanager").get_secret_value(SecretId=secret_arn)
        _secret.append(response["SecretString"])
    return {"key": participant_key(_secret[0], vp_id)}
'''


def vnc_viewer_key_resources() -> Dict[str, Any]:
    """The function the launch path asks for one participant's live view key.

    It alone in the Virtual Participant stack reads the deployment's signing
    secret; each task is given the key of its own participant.
    """
    text = """
VncViewerKeyFunctionRole:
  Type: AWS::IAM::Role
  Properties:
    AssumeRolePolicyDocument:
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal:
            Service: !Sub "lambda.${AWS::URLSuffix}"
          Action: sts:AssumeRole
    ManagedPolicyArns:
      - !Sub "arn:${AWS::Partition}:iam::aws:policy/AWSXRayDaemonWriteAccess"
    PermissionsBoundary: !If
      - HasPermissionsBoundary
      - !Ref PermissionsBoundaryArn
      - !Ref AWS::NoValue
    Policies:
      - PolicyName: WriteLogs
        PolicyDocument:
          Version: "2012-10-17"
          Statement:
            - Effect: Allow
              Action:
                - logs:CreateLogStream
                - logs:PutLogEvents
              Resource: !GetAtt VncViewerKeyFunctionLogGroup.Arn
      - !If
        - HasVncTokenSigningSecret
        - PolicyName: ReadVncTokenSigningSecret
          PolicyDocument:
            Version: "2012-10-17"
            Statement:
              - Effect: Allow
                Action: secretsmanager:GetSecretValue
                Resource: !Ref VncTokenSigningSecretArn
              - Effect: Allow
                Action: kms:Decrypt
                Resource: !Ref CustomerManagedEncryptionKeyArn
                Condition:
                  StringEquals:
                    "kms:ViaService": !Sub "secretsmanager.${AWS::Region}.${AWS::URLSuffix}"
        - !Ref AWS::NoValue
VncViewerKeyFunctionLogGroup:
  Type: AWS::Logs::LogGroup
  Properties:
    LogGroupName: !Sub "/${AWS::StackName}/lambda/VncViewerKey"
    RetentionInDays: !Ref CloudWatchLogsExpirationInDays
    KmsKeyId: !Ref CustomerManagedEncryptionKeyArn
VncViewerKeyFunction:
  Type: AWS::Lambda::Function
  Metadata:
    cfn_nag:
      rules_to_suppress:
        - id: W89
          reason: "Function only calls AWS public APIs; no VPC resources"
        - id: W92
          reason: "Reserved concurrency not required; invoked once per launch"
  Properties:
    Description: The live view key of one Virtual Participant
    Handler: index.handler
    Runtime: python3.12
    Timeout: 15
    MemorySize: 128
    Role: !GetAtt VncViewerKeyFunctionRole.Arn
    LoggingConfig:
      LogGroup: !Ref VncViewerKeyFunctionLogGroup
    TracingConfig:
      Mode: Active
    Environment:
      Variables:
        SIGNING_SECRET_ARN: !Ref VncTokenSigningSecretArn
    Code:
      ZipFile: CODE
"""
    resources = cfn_yaml.loads(text)
    resources["VncViewerKeyFunction"]["Properties"]["Code"]["ZipFile"] = (
        VNC_VIEWER_KEY_FUNCTION_CODE.lstrip("\n")
    )
    return resources


#: The state that asks the key function for the participant's key, and the one
#: that carries on without it, inserted ahead of RunTask in the state machine's
#: ECS dispatch states. A launch whose key cannot be obtained still starts the
#: Virtual Participant; its live view refuses every viewer. Transient Lambda
#: errors are retried first, and the Catch covers an invocation that still fails; ResultSelector's ``$.Payload.key`` relies on the key
#: function returning ``key`` on every path it does not raise from (a missing
#: field would be a States.Runtime error, which no Catch takes).
VNC_VIEWER_KEY_STATES = (
    '"DeriveVncViewerKey": { '
    '"Type": "Task", '
    '"Comment": "The live view key of this participant, which RunTask passes to its task.", '
    '"Resource": "arn:${AWS::Partition}:states:::lambda:invoke", '
    '"Parameters": { "FunctionName": "${VncViewerKeyFunction.Arn}", '
    '"Payload": { "virtualParticipantId.$": "$.data.virtualParticipantId" } }, '
    '"ResultSelector": { "key.$": "$.Payload.key" }, '
    '"ResultPath": "$.vncViewerKey", '
    '"Retry": [ { "ErrorEquals": ["Lambda.ServiceException", "Lambda.TooManyRequestsException", '
    '"Lambda.SdkClientException", "Lambda.AWSLambdaException"], '
    '"IntervalSeconds": 1, "MaxAttempts": 3, "BackoffRate": 2 } ], '
    '"Catch": [ { "ErrorEquals": ["States.ALL"], "ResultPath": null, "Next": "NoVncViewerKey" } ], '
    '"Next": "RunTask" }, '
    '"NoVncViewerKey": { '
    '"Type": "Pass", '
    '"Result": { "key": "" }, '
    '"ResultPath": "$.vncViewerKey", '
    '"Next": "RunTask" }, '
)

#: The RunTask container override that hands the key to the task.
VNC_VIEWER_KEY_OVERRIDE = (
    '{ "Name": "VNC_VIEWER_KEY", "Value.$": "$.vncViewerKey.key" }'
)
