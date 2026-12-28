---
title: "AWS Well-Architected Framework Assessment"
deployment: [cloud]
---

Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
SPDX-License-Identifier: MIT-0

# AWS Well-Architected Framework Assessment

This document assesses the Live Meeting Assistant (LMA) against the six pillars of the AWS Well-Architected Framework.

## Executive Summary

The Live Meeting Assistant (LMA) demonstrates strong alignment with AWS Well-Architected principles, particularly in operational excellence, security, and reliability. The solution leverages a fully serverless, event-driven architecture to provide a scalable, resilient real-time meeting transcription and AI assistance platform with built-in monitoring, error handling, and security controls. Areas for potential enhancement include cost optimization through more granular controls and sustainability considerations through resource efficiency improvements.

## 1. Operational Excellence

### Strengths

- **Infrastructure as Code**: The entire solution is deployed using 11 nested CloudFormation stacks orchestrated by `lma-main.yaml`, enabling consistent, repeatable deployments.
- **Operational Alerting**: Each deployment creates an SNS topic for operational alerts and 18 CloudWatch alarms that notify it, covering the transcription pipeline end to end: the Kinesis stream's rejected writes and consumer lag, the Call Event Processor's errors and throttles, the queue of records that could not be processed, transcript deletions that did not complete, transcriber target and task health, REST API server errors, Amazon Bedrock throttling, Amazon Transcribe concurrent-stream headroom against the account quota, the stale-meeting reaper's schedule, Virtual Participant launch failures, transcript segment writes that did not land, meetings that streamed audio and produced no transcript, meeting lifecycle events that could not be put on the meeting event bus, results of the LMA REST API not delivered live to their WebSocket subscribers, and server errors of the backend API functions the transcriber and the Virtual Participant invoke. All but the last five read a metric an AWS service publishes on its own, so they depend on no application code; those five read metrics LMA publishes. Each alarm carries a description written as the first steps of a runbook. Alarms can be switched off as a group with `EnableOperationalAlarms`. See [Monitoring & Alerting](./monitoring.md).
- **A Single Operational Dashboard**: One CloudWatch dashboard per deployment, named `<stack-name>-<region>`, consolidates Transcribe concurrency against its quota, Kinesis throughput and rejected writes, consumer lag, queue depth, Call Event Processor concurrency and duration, Bedrock invocations and throttles, ECS task counts for both clusters, Virtual Participant memory use, load-balancer target health, REST API errors and latency, server errors of the transcriber's and the Virtual Participant's backend API functions, realtime WebSocket API activity — alongside four CloudWatch Logs Insights tables surfacing recent errors from the Call Event Processor, the Virtual Participant launch state machine, and both Fargate containers. One band reads the metrics LMA publishes itself: meetings started and ended, live audio sessions opened, time to a meeting's first transcript segment, transcript segment writes and their failures, meetings that produced no transcript, the meeting lifecycle events put on the meeting event bus and their failures, and results of the LMA REST API not delivered live to their WebSocket subscribers.
- **Selective X-Ray Tracing**: A small number of Lambda functions across the stacks set `TracingConfig: Mode: Active`, and the Virtual Participant launch state machine enables tracing, giving per-invocation timing for those components. This is per-component instrumentation rather than an end-to-end trace; see the recommendation below.
- **Real-Time Stream Processing**: Kinesis Data Streams buffer transcription events, decoupling ingestion from processing and enabling observability into pipeline throughput.
- **Observability**: Detailed logging across all components with configurable retention periods (1 to 3653 days via `CloudWatchLogsExpirationInDays` parameter), with each Lambda function writing to a dedicated, KMS-encrypted log group.
- **Operational Tooling**: Includes load testing utilities, local SAM invocation targets, and comprehensive linting (cfn-lint, pylint, bandit, mypy, ESLint).
- **Configurable Templates**: LLM prompt templates, chat button configurations and voice assistant settings stored in a DynamoDB configuration table enable runtime customization without redeployment.

### Recommendations

- Consider implementing canary deployments for safer updates to production environments.
- Add automated integration tests to validate end-to-end audio-to-transcript workflows before deployment.
- **Extend application metrics past the transcription path.** The meeting-lifecycle group is published and alarmed on, but the MicroVM ASR engine and the Meeting Assistant publish nothing, and the Virtual Participant publishes only its Nova Sonic quota refusals. So the fraction of Virtual Participant joins that fail and on which trigger, how often ASR falls back to Amazon Transcribe, and assistant and Bedrock latency and failure rates are all still diagnosable only by reading log groups. The namespace convention and the emitters those need already exist — one in Python in the AI stack's transcript enrichment layer, and TypeScript copies in the transcriber's and the Virtual Participant's own source trees. What remains per component beyond that is choosing the metrics and checking that any dimension's value space is closed before it becomes a billed dimension. See [Monitoring & Alerting](./monitoring.md#what-is-not-published-yet).
- **Make tracing end-to-end.** X-Ray is enabled on only a minority of the solution's Lambda functions — four of the AI stack's forty, and a handful elsewhere — and the ECS Fargate services (WebSocket transcriber, Virtual Participant) are not instrumented at all, so no single trace spans audio ingestion through to a transcript segment reaching the web UI. Enabling tracing on the functions in the transcription path, and instrumenting the Fargate services, would give the request correlation the architecture is otherwise well suited to.
- **Subscribe the alerts topic to something the team owns**, rather than leaving the `AdminEmail` subscription as the only route — a distribution list, AWS Chatbot, or an on-call system. Note that an email subscription delivers nothing until it is confirmed, so a pipeline-deployed stack starts with no working subscriber. See [Monitoring & Alerting](./monitoring.md#alerting-a-team-rather-than-one-person).

## 2. Security

### Strengths

- **Defense in Depth**: Multiple security layers including IAM roles with least privilege, customer-managed KMS encryption at rest (DynamoDB, S3, CloudWatch Logs), and TLS 1.2+ for all data in transit.
- **Enterprise IAM Governance**: Comprehensive support for IAM permissions boundaries via the `InstallationPermissionsBoundaryArn` parameter, applied to all IAM roles created during installation to comply with organizational Service Control Policies (SCPs).
- **Content Safety**: Integration with Amazon Bedrock Guardrails to enforce content policies, block sensitive information, and prevent model misuse in meeting assistant responses.
- **Authentication**: Amazon Cognito User Pool with optional MFA, JWT token verification with signature validation, admin group for elevated access, and configurable email domain restrictions for self-registration.
- **Authorization**: Fine-grained access controls with separate IAM roles per component and authorization per API field (the REST API's role manifest and resolver checks).
- **Data Protection**: Customer-managed KMS key encrypts DynamoDB tables, S3 buckets, and CloudWatch Log groups. All API communications are encrypted end-to-end via HTTPS/TLS.
- **MCP API Key Security**: API keys are stored as SHA-256 hashes in DynamoDB — never in plaintext. A custom Lambda authorizer validates keys via hash lookup with rate limiting (100 req/sec, burst 50).
- **WAF Integration**: Optional WAFv2 Web Application Firewall with IP-based allow-listing for regional resources (API Gateway, ALB).
- **Network Isolation**: VPC with public/private subnets, NAT gateway, and security groups for network-level access control between Fargate tasks and other components.
- **Automated Security Scanning in CI/CD**: The repository integrates the AWS [Sample Security Review Tool (SRT)](https://github.com/aws-samples/sample-security-review-tool) — a multi-scanner harness covering Bandit (Python), Semgrep (multi-language SAST), Checkov (CloudFormation IaC), Syft (SBOM/dependency inventory), and an AWS-resource security-matrix. SRT runs locally via `make srt` and automatically in GitLab CI on merge requests targeting `develop` ([`.gitlab-ci.yml`](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/develop/.gitlab-ci.yml) — see [Security Scanning](./security-scanning.md)). Review decisions live in `.srt/suppressions.json`, which is tracked in git via a negative-gitignore rule, so the pipeline shares the team's curated decisions and fails the merge request when new HIGH-priority findings appear. SRT's working database, `.srt/issues.json`, is generated per run and is seeded from the tracked decisions on a fresh checkout.
- **Documented Threat Model**: The repository includes a dedicated `threat-modeling/` directory with architecture, threat-analysis, and risk-assessment artifacts.

### Recommendations

- **Privacy Controls**:
  - Document and maintain a formal data inventory covering: live audio streams (in-transit), stereo audio recordings (S3), meeting transcripts (DynamoDB), AI-generated summaries (DynamoDB), Knowledge Base vectors (S3 Vectors), and MCP API keys (DynamoDB, hashed)
  - Enforce data classification labels: Customer Confidential (audio, transcripts, summaries), Restricted (credentials, API keys), Internal (metadata, logs, prompt templates)
  - Document retention policies: DynamoDB TTL default 90 days (`MeetingRecordExpirationInDays`), S3 lifecycle policies for audio recordings, configurable CloudWatch log retention
  - Implement and document deletion capabilities: meeting-level deletion via LMA API mutations, bulk TTL-based expiration, S3 object lifecycle transitions
  - Consider enabling [Amazon Macie](https://docs.aws.amazon.com/macie/latest/user/what-is-macie.html) on recording S3 buckets to automatically discover PII in stored audio transcripts
- **Production Logging Security**:
  - **Keep `LogLevel` at INFO (the default) or above for production deployments.** At INFO and above, the functions and containers log identifiers, sizes and outcomes rather than transcript text, prompts, model output or chat messages; that content is written only at DEBUG, which is for diagnosing a problem
  - The three inline Lambda functions in `lma-main.yaml` that configure the Python `logging` module — the KMS key monitor, the S3 bucket cleanup handler and the recordings-bucket notification handler — read their level from the `LOG_LEVEL` environment variable, which the template wires to the stack's `LogLevel` parameter, so setting `LogLevel` applies to them. The remaining inline functions in that template are CloudFormation custom resources that use `print()` rather than a logger, so their output appears regardless of `LogLevel`; what they print is the custom-resource event (stack parameters and resource properties), not meeting content
  - Secret-valued stack parameters are routed to the nested stacks that need them rather than to these custom resources, whose events carry only structural values — stack and resource names, lengths, language and model selections, LMA settings and S3 notification properties. Keep that separation when adding a custom resource: pass a secret by reference (an SSM parameter name or a Secrets Manager ARN) so the resource reads it at runtime
  - Log lines at INFO and above carry identifiers such as call IDs, user email addresses and participant names; treat the log groups as holding personal data
  - Implement log filtering and masking for any essential INFO-level logs that must be retained
  - Regularly audit CloudWatch log groups to ensure no meeting content or PII is being captured at production log levels
- **CloudFront Security Enhancement**:
  - The distribution's response headers policy sends a Content-Security-Policy that names the origins the web UI uses, with Strict-Transport-Security, X-Content-Type-Options, X-Frame-Options (when the `AllowedEmbedOrigins` stack parameter is empty), Referrer-Policy, Permissions-Policy and Cross-Origin-Resource-Policy; see [Response headers](infrastructure-and-security.md#response-headers). Keep the policy in step with any origin a customised UI adds
  - Create a custom domain with a custom ACM certificate for the CloudFront distribution
  - Enforce TLS 1.2 or greater protocol in the CloudFront security policy
- **Additional WAF Protection**:
  - Consider deploying a WAF WebACL with GLOBAL scope in us-east-1 for CloudFront distribution protection (currently WAF only covers regional resources)
  - Enable core rule sets (AWS Managed Rules) including protections against XSS and SQL injection
  - `ApiAllowedIPv4Ranges` associates an AWS WAF web ACL with the REST API for additional API-layer protection
- **Bedrock Guardrails**: Ensure Guardrails are configured for all production deployments to prevent the meeting assistant from generating harmful content, leaking sensitive meeting data in responses, or being manipulated via prompt injection in meeting transcripts.
- Consider implementing VPC endpoints for enhanced network isolation of Bedrock, DynamoDB, and S3 access.
- **Extend automated scanning coverage**: SRT covers Python, CloudFormation, and SBOM analysis well, but consider also adding (a) JavaScript/TypeScript SAST against the React UI bundle and Lambda code, (b) `npm audit` / Snyk against the UI and Virtual Participant lockfiles, and (c) container scanning (e.g., Trivy or ECR enhanced scanning) against the Virtual Participant Docker image.
- **Triage the current SRT backlog**: A first scan against v0.3.2 reports ~65 HIGH-priority open findings (53 from Bandit + Semgrep, 12 from the AWS security-matrix). These should be reviewed and either fixed or explicitly suppressed with a written rationale before the `srt_security_review` job becomes a hard merge gate.
- Consider adding CloudTrail integration for comprehensive API activity monitoring.

## 3. Reliability

### Strengths

- **Fault Isolation**: Modular architecture with 11 nested stacks and clear separation of concerns limits blast radius of failures.
- **Serverless Resilience**: Lambda functions, API Gateway, DynamoDB, Kinesis, and Cognito are all managed services with built-in redundancy and automatic recovery.
- **Kinesis Buffering**: Kinesis Data Streams decouple real-time transcription from event processing, providing buffering during processing delays or Lambda throttling.
- **DynamoDB Auto-Scaling**: On-demand capacity mode automatically handles variable meeting loads without provisioning.
- **ECS Fargate Auto-Scaling**: WebSocket server tasks scale based on connection demand and CPU/memory utilization.
- **Multi-AZ Deployment**: VPC spans 2 Availability Zones with public/private subnets for high availability of Fargate tasks and ALB.
- **Data Durability**: DynamoDB provides 99.999% durability, S3 provides 99.999999999% durability for audio recordings.
- **Graceful Degradation**: Meeting transcription continues even if the AI assistant experiences transient failures — transcripts are persisted independently of summary generation.

### Recommendations

- Implement circuit breakers for external service dependencies (Tavily, ElevenLabs, Simli, external MCP servers).
- Add chaos engineering practices to test resilience under various failure scenarios (Kinesis shard splits, Transcribe throttling, Bedrock capacity limits).
- Consider multi-region deployment options for disaster recovery of critical meeting data.
- Implement health check endpoints for the WebSocket server beyond ALB target group checks.

## 4. Performance Efficiency

### Strengths

- **Real-Time Streaming Pipeline**: End-to-end latency from speech to displayed transcript is typically a few seconds, achieved via WebSocket streaming → Transcribe Streaming → Kinesis → Lambda processing → realtime WebSocket API subscriptions.
- **Kinesis Data Streams**: Provides low-latency, high-throughput buffering for transcription events with configurable shard count for scaling.
- **ECS Fargate Auto-Scaling**: WebSocket server scales horizontally to handle concurrent meeting sessions and audio connections.
- **Lambda Concurrency**: Configurable reserved concurrency for the Call Event Processor prevents noisy-neighbor effects across meetings.
- **Configurable Model Selection**: Operators can select different Bedrock foundation models (Claude, Nova) to optimize the quality-latency-cost tradeoff for their use case.
- **Realtime Subscriptions**: the realtime WebSocket API pushes updates to the UI without polling overhead (the UI polls only where WebSockets cannot reach the API).
- **CDN Optimization**: CloudFront with configurable price classes (PriceClass_100/200/All) optimizes latency for target user geographies.

### Recommendations

- Implement adaptive Kinesis shard scaling based on active meeting count and event throughput.
- Consider caching frequently used LLM prompt templates in Lambda warm starts rather than reading from DynamoDB per invocation.
- Evaluate Graviton-based Fargate tasks for the WebSocket server for improved price-performance.
- Optimize Virtual Participant Chromium containers for faster cold-start times when joining meetings.

## 5. Cost Optimization

### Strengths

- **Serverless Pay-per-Use**: Lambda, API Gateway, DynamoDB on-demand, and Kinesis charge only for actual meeting processing — no idle resource costs beyond base infrastructure (~$10/month).
- **DynamoDB TTL for Automatic Cleanup**: Meeting records automatically expire after configurable retention period (default 90 days), preventing unbounded storage growth.
- **Configurable Model Selection**: Operators can choose cost-appropriate Bedrock models — e.g., Nova for routine summaries vs. Claude for complex meeting analysis — balancing cost against quality.
- **Optional Components**: Virtual Participant, Voice Assistant, Knowledge Base, and WAF can all be disabled when not needed, eliminating their costs entirely.
- **CloudFront Price Classes**: Configurable CDN coverage (North America/Europe only vs. global) allows cost optimization based on user distribution.
- **Resource Lifecycle Management**: Configurable CloudWatch log retention, S3 lifecycle policies, and DynamoDB TTL prevent indefinite resource accumulation.

### Recommendations

- Implement cost allocation tags across all stacks to track expenses by deployment, meeting volume, or organizational unit.
- Consider Bedrock [Application Inference Profiles](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-profiles-create.html) for cost attribution of model invocations.
- Add cost anomaly detection to identify unexpected usage patterns (e.g., runaway meetings, excessive agent tool calls).
- Evaluate Kinesis Data Streams on-demand capacity mode vs. provisioned shards based on meeting patterns.
- Implement VP (Virtual Participant) warm pool sizing recommendations based on meeting schedule patterns to avoid unnecessary EC2/Fargate costs.
- Add budget alerts and cost controls to prevent unexpected costs during high-volume meeting periods.
- Leverage Bedrock Guardrails to constrain model behavior and reduce the risk of costly token overuse from verbose or looping agent responses.

## 6. Sustainability

### Strengths

- **Serverless Architecture**: Lambda, API Gateway, and DynamoDB consume resources only when actively processing meetings — no idle compute.
- **TTL-Based Data Lifecycle**: Automatic expiration of meeting records after 90 days (configurable) reduces long-term storage footprint without manual intervention.
- **Regional Deployment**: Solution can be deployed in regions with lower carbon footprints.
- **Efficient Stream Processing**: Kinesis batching and Lambda event source mapping minimize per-event overhead.

### Recommendations

- Evaluate AWS Graviton-based Lambda functions and Fargate tasks for improved energy efficiency.
- Implement S3 Intelligent-Tiering for audio recordings to automatically move infrequently accessed recordings to lower-energy storage classes.
- Add sustainability metrics to track carbon footprint of meeting processing workflows.
- Consider implementing regional routing to process meetings in regions with lower carbon intensity.
- Optimize Virtual Participant container images to reduce pull times and associated compute during scaling events.
- Consider shorter default TTL periods for non-essential data (e.g., intermediate transcript segments) while retaining final summaries longer.

## Component-Specific Assessments

### WebSocket Transcriber (ECS Fargate)

- **Strengths**: Stateless design allows horizontal scaling; ALB health checks enable automatic replacement of unhealthy tasks; Fargate eliminates server management overhead.
- **Considerations**: Monitor task count against concurrent meeting limits; implement connection draining for graceful task replacement during deployments.

### Call Event Processor (Lambda + Strands Agents)

- **Strengths**: Serverless scaling per meeting; Strands SDK provides structured agent orchestration with tool use; Bedrock Guardrails prevent harmful outputs.
- **Considerations**: Monitor Lambda duration and memory for cost optimization; implement timeout handling for long-running agent tool chains.

### Virtual Participant (ECS Fargate + Playwright)

- **Strengths**: Headless Chromium provides cross-platform meeting support (Zoom, Teams, Chime, WebEx, Google Meet); Step Functions scheduler manages lifecycle.
- **Considerations**: Monitor warm pool costs; implement auto-shutdown for idle VP instances; consider Graviton-based tasks for cost reduction.

### MCP Server Integration (API Gateway)

- **Strengths**: SHA-256 hashed API keys, Lambda authorizer, rate limiting, structured access logging, optional WAF protection.
- **Considerations**: Monitor for API key rotation compliance; implement key expiration policies; audit MCP server access patterns.

## Conclusion

The Live Meeting Assistant demonstrates strong alignment with AWS Well-Architected principles, providing a robust foundation for real-time meeting transcription and AI assistance workloads. The serverless, event-driven architecture provides automatic scaling and resilience, while the comprehensive security controls (encryption, IAM boundaries, Cognito auth, Bedrock Guardrails) create a solution that can be deployed with confidence in production environments.

Key strengths include the real-time streaming pipeline achieving few-second end-to-end latency, the modular nested stack architecture enabling independent component updates, and the built-in data lifecycle management via DynamoDB TTL. The solution's extensibility through MCP server integration, Lambda hooks, and configurable LLM templates allows customization for diverse organizational needs.

Areas for potential enhancement include application-level metrics for the Virtual Participant, ASR and assistant components to complement those already published for the transcription path, end-to-end request tracing, CloudFront security headers, more granular cost controls, and sustainability optimizations. By addressing these recommendations, the solution can further improve its alignment with Well-Architected best practices.
