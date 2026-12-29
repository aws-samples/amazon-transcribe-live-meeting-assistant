---
title: "Prerequisites and Deployment Guide"
deployment: [cloud]
---

# Prerequisites and Deployment Guide

This guide covers everything you need to deploy the Live Meeting Assistant (LMA) solution, from AWS account requirements through your first login.

## Quick Deploy

Choose a Region and select **Launch Stack**. The AWS CloudFormation console opens with the LMA template loaded. Enter an **Admin Email Address** (your temporary password is sent there), optionally an **Authorized Account Email Domain(s)** to let colleagues sign up, acknowledge the IAM capabilities checkbox, and choose **Create stack**.

| Region | Launch Stack |
|--------|-------------|
| US East (N. Virginia) | [![Launch Stack](https://cdn.rawgit.com/buildkite/cloudformation-launch-stack-button-svg/master/launch-stack.svg)](https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/create/review?templateURL=https://s3.us-east-1.amazonaws.com/aws-ml-blog-us-east-1/artifacts/lma/lma-main.yaml&stackName=LMA) |
| US West (Oregon) | [![Launch Stack](https://cdn.rawgit.com/buildkite/cloudformation-launch-stack-button-svg/master/launch-stack.svg)](https://us-west-2.console.aws.amazon.com/cloudformation/home?region=us-west-2#/stacks/create/review?templateURL=https://s3.us-west-2.amazonaws.com/aws-ml-blog-us-west-2/artifacts/lma/lma-main.yaml&stackName=LMA) |
| Asia Pacific (Tokyo) | [![Launch Stack](https://cdn.rawgit.com/buildkite/cloudformation-launch-stack-button-svg/master/launch-stack.svg)](https://ap-northeast-1.console.aws.amazon.com/cloudformation/home?region=ap-northeast-1#/stacks/create/review?templateURL=https://s3.ap-northeast-1.amazonaws.com/aws-bigdata-blog-replica-ap-northeast-1/artifacts/lma/lma-main.yaml&stackName=LMA) |
| Europe (Ireland) | [![Launch Stack](https://cdn.rawgit.com/buildkite/cloudformation-launch-stack-button-svg/master/launch-stack.svg)](https://eu-west-1.console.aws.amazon.com/cloudformation/home?region=eu-west-1#/stacks/create/review?templateURL=https://s3.eu-west-1.amazonaws.com/aws-bigdata-blog-replica-eu-west-1/artifacts/lma/lma-main.yaml&stackName=LMA) |

Deployment takes about 35–40 minutes. Before you launch, enable access to the [Amazon Bedrock models](#amazon-bedrock-model-access) LMA uses in that Region. When the stack reaches **CREATE_COMPLETE**, [set your password](#setting-your-password) and continue with the [Quick Start Guide](quick-start-guide.md). If you are updating a stack from 0.3.x, read the [v0.4.0 upgrade notes](stack-updates-and-upgrades.md#v040) first, because several stack parameters moved to the Configuration page.

The rest of this page explains the prerequisites, the [key parameters](#key-parameters-to-configure), deploying with the [LMA CLI](#option-1-using-lma-cli-recommended) instead, and what the stack creates.

## Table of Contents

- [Quick Deploy](#quick-deploy)
- [AWS Account Requirements](#aws-account-requirements)
- [Amazon Bedrock Model Access](#amazon-bedrock-model-access)
- [Knowledge Base Options](#knowledge-base-options)
- [Deploy the CloudFormation Stack](#deploy-the-cloudformation-stack)
- [Key Parameters to Configure](#key-parameters-to-configure)
- [What the Stack Creates](#what-the-stack-creates)
- [Deployment Time](#deployment-time)
- [Setting Your Password](#setting-your-password)
- [Next Steps](#next-steps)

## AWS Account Requirements

You need an AWS account with permissions to create and manage the following services:

- Amazon S3
- Amazon CloudFront
- Amazon Cognito
- Amazon API Gateway
- Amazon Kinesis
- AWS Fargate (ECS)
- Elastic Load Balancing (ALB)
- Amazon Bedrock
- Amazon VPC
- AWS IAM (roles and policies)
- AWS Lambda
- AWS CloudFormation

Your IAM user or role must have sufficient privileges to create IAM roles and policies, launch CloudFormation stacks, and provision resources across these services. Using an account with **AdministratorAccess** is the simplest approach for initial deployment.

## Amazon Bedrock Model Access

Before deploying LMA, you must enable access to the following foundation models in your target AWS region via the Amazon Bedrock console:

**Required models:**

- **Amazon Titan Text Embeddings V2** -- Used for generating text embeddings in the knowledge base.
- **Anthropic Claude models (Claude 4+)** -- LMA supports the Claude 4 generation (Haiku 4.5, Sonnet 4.5, Sonnet 4.6, Opus 4.1, Opus 4.6) and the Claude 5 generation (Haiku 5.5, Sonnet 5.5, Opus 5.5) for the meeting assistant and summarization. Enable access to whichever you intend to select; the defaults are Claude Sonnet 5.5 for summaries, Claude Haiku 5.5 for the meeting assistant and Claude Haiku 4.5 for its knowledge bases.
- **Amazon Nova models** -- Supported as alternative LLM options for the meeting assistant and summarization.

To enable model access:

1. Open the [Amazon Bedrock console](https://console.aws.amazon.com/bedrock/).
2. Navigate to **Model access** in the left sidebar.
3. Click **Manage model access**.
4. Select the models listed above and submit your access request.
5. Wait for access status to show **Access granted** before proceeding.

## Knowledge Base Options

LMA offers three options for configuring the Bedrock Knowledge Base, which enables the meeting assistant to answer questions using your organization's documents:

### Option 1: No Knowledge Base (STRANDS_BEDROCK)

Select **STRANDS_BEDROCK** as the MeetingAssistService parameter. This deploys the Strands-based meeting assistant without a knowledge base. The assistant can still answer questions about the current meeting transcript, but will not have access to supplemental documents.

### Option 2: Auto-Create Knowledge Base (STRANDS_BEDROCK_WITH_KB Create)

Select **STRANDS_BEDROCK_WITH_KB** as the MeetingAssistService and choose **Create** for the Transcript Knowledge Base option. LMA will automatically provision a Bedrock Knowledge Base for you.

To populate the knowledge base with your own content, you can provide:

- **S3 bucket with documents** -- Specify an S3 bucket containing your documents (PDFs, text files, etc.) that the assistant should reference.
- **Web crawling URLs** -- Provide URLs for the knowledge base to crawl and index.

You can configure both sources to give the assistant access to a broad set of reference material.

### Option 3: Use an Existing Knowledge Base (STRANDS_BEDROCK_WITH_KB Use Existing)

Select **STRANDS_BEDROCK_WITH_KB** as the MeetingAssistService and choose **Use Existing** for the Transcript Knowledge Base option. You will need to provide your existing **Knowledge Base ID**.

You can find the Knowledge Base ID in the Amazon Bedrock console under **Knowledge bases**.

![Knowledge Base ID location in the Bedrock console](../images/readme-knowledgebase-id.png)

## Deploy the CloudFormation Stack

### Option 1: Using LMA CLI (Recommended)

Install the CLI and deploy in one command:

```bash
pip install -e lib/lma_sdk lib/lma_cli_pkg
lma-cli deploy --stack-name LMA --admin-email user@example.com --wait
```

The CLI auto-selects the correct template for your region and streams deployment events in real-time. See the [LMA CLI Reference](lma-cli.md) for all options.

### Option 2: Using AWS Console

Use the **Launch Stack** button for your Region in the [Quick Deploy](#quick-deploy) table at the top of this page. It opens the CloudFormation console with the LMA template pre-loaded. Review the parameters, acknowledge the IAM capabilities checkbox, and choose **Create stack**.

## Key Parameters to Configure

While the stack has many configurable parameters, pay special attention to these:

- **Admin Email** -- The email address for the initial admin user. A temporary password will be sent to this address. Using a plus-alias format (e.g., `jdoe+admin@example.com`) is recommended so you can easily create additional test users later.

- **Authorized Account Email Domain** -- The email domain (e.g., `example.com`) that restricts which users can create accounts. Only email addresses matching this domain will be allowed to sign up.

- **MeetingAssistService** -- Choose the meeting assistant backend:
  - `STRANDS_BEDROCK` -- Strands agent without a knowledge base.
  - `STRANDS_BEDROCK_WITH_KB` -- Strands agent with a Bedrock Knowledge Base.

- **Transcript Knowledge Base** -- Default value is `BEDROCK_KNOWLEDGE_BASE`. When using `STRANDS_BEDROCK_WITH_KB`, choose **Create** to auto-provision a new knowledge base or **Use Existing** to reference one you already have.

- **EnableMicrovmAsr** -- Default `true`. Deploys the [ASR MicroVM speech engine](microvm-asr.md), an alternative to Amazon Transcribe for Stream Audio/Video, the Chrome extension, the Desktop Capture apps and the Virtual Participant, which [voice enrollment](voice-enrollment.md) also needs. Amazon Transcribe is the default engine for every meeting source; with the engine deployed, an Admin moves a kind of meeting onto it in the Transcription Engine section of the Configuration page. It is deployed only in Regions with AWS Lambda MicroVMs (us-east-1, us-east-2, us-west-2, ap-northeast-1 and eu-west-1); elsewhere every meeting uses Amazon Transcribe. Set it to `false` to leave the engine undeployed. While the Amazon Transcribe settings on the Configuration page use content redaction (the Regulated presets turn it on), a custom vocabulary or language model, language identification, or a language the deployed speech model does not support (see [Languages](microvm-asr.md#languages)), meetings stay on Amazon Transcribe automatically, because this engine does not offer those options. Its transcript quality is below Amazon Transcribe's and has not been benchmarked, so measure it in a dev stack before moving a kind of meeting onto it (see [MicroVM ASR](microvm-asr.md)). The first deployment builds the engine's image, which adds several minutes.

For a complete list of all available parameters, see the [CloudFormation Parameters Reference](cloudformation-parameters.md).

## What the Stack Creates

The CloudFormation deployment provisions the following resources:

- **Amazon S3 buckets** -- For storing recordings, documents, and web application assets.
- **AWS Fargate WebSocket server with ALB** -- Handles real-time audio streaming from the browser.
- **Amazon Kinesis Data Streams** -- Ingests and processes streaming transcript data.
- **Strands agent resources** -- Powers the AI meeting assistant, including Lambda functions and agent configuration.
- **Amazon Bedrock Knowledge Base** (optional) -- Provides document-grounded answers when configured.
- **Amazon API Gateway REST and WebSocket APIs** -- The LMA API, and the real-time updates between the backend and the web UI.
- **Amazon CloudFront distribution and Amazon Cognito** -- Serves the LMA web application with user authentication and authorization.
- **Amazon VPC** -- Network isolation for Fargate tasks and other compute resources.
- **ASR MicroVM speech engine** (by default, in Regions with AWS Lambda MicroVMs) -- A MicroVM image with the speech and speaker models, and the Lambda function that launches one MicroVM per meeting and terminates it when the meeting ends.
- **IAM roles and policies** -- Least-privilege permissions for all service components.

## Deployment Time

The full stack deployment typically takes **35 to 40 minutes** to complete. You can monitor progress in the CloudFormation console under the **Events** tab for your stack.

Do not attempt to use the application until the stack status shows **CREATE_COMPLETE**.

## Setting Your Password

Once deployment is complete, you will receive an email at the Admin Email address you specified during setup. This email contains a temporary password.

1. Open the LMA application URL (found in the CloudFormation stack **Outputs** tab).
2. Enter the Admin Email and the temporary password from the email.

   ![LMA login screen](../images/readme-app-login.png)

3. You will be prompted to create a new password. Your new password must meet the following requirements:
   - At least 8 characters long
   - Contains at least one uppercase letter
   - Contains at least one lowercase letter
   - Contains at least one number
   - Contains at least one special character

   ![LMA first login password change](../images/readme-lma-first-login.png)

4. After setting your new password, you will be logged in to the LMA application.

## Next Steps

- [Quick Start Guide](quick-start-guide.md) -- Walk through your first meeting with LMA.
- [CloudFormation Parameters Reference](cloudformation-parameters.md) -- Detailed descriptions of every stack parameter.
- [Developer Guide](developer-guide.md) -- Instructions for building LMA from source.
