---
title: "Custom Domain for the Web UI"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Custom Domain for the Web UI

By default the LMA web UI is served from the domain name CloudFront generates for
its distribution, for example `https://d1234abcdefgh.cloudfront.net/`. Two
optional stack parameters serve it from a name of your own, such as
`https://lma.example.com/`, instead.

## Table of Contents

- [Overview](#overview)
- [Before you start](#before-you-start)
- [Step 1: Get a certificate in us-east-1](#step-1-get-a-certificate-in-us-east-1)
- [Step 2: Set the parameters](#step-2-set-the-parameters)
- [Step 3: Create the DNS record](#step-3-create-the-dns-record)
- [What uses the custom domain](#what-uses-the-custom-domain)
- [Removing the custom domain](#removing-the-custom-domain)
- [Troubleshooting](#troubleshooting)

## Overview

| Parameter | What it is |
|-----------|------------|
| `WebAppCustomDomainName` | The fully qualified domain name to serve the web UI from, for example `lma.example.com`: no scheme, path, trailing dot or wildcard. |
| `WebAppCustomDomainCertificateArn` | The ARN of an AWS Certificate Manager (ACM) certificate that covers that name, in the **us-east-1** Region. |

Both are under **Amazon CloudFront Configuration** in the CloudFormation console
and both default to empty. With both empty, the stack deploys exactly as it does
without them. Set both or neither: the stack's template rules refuse one without
the other, and the certificate parameter refuses an ARN from any Region but
us-east-1, so either mistake is reported on the parameters page rather than part
way through the deployment.

When they are set, the stack adds the name to the web UI's CloudFront
distribution as an alternate domain name, serves it with your certificate
(SNI, TLS 1.2 or later, the same minimum as the default certificate), and builds
the web UI URLs it emits on the name. The stack does not create the DNS record:
until you create it, nothing is served on the custom name.

## Before you start

- You need to be able to create DNS records for the name.
- The name must not already be an alternate domain name of another CloudFront
  distribution, in any AWS account. CloudFront refuses a name that is
  (`CNAMEAlreadyExists`); remove it from the other distribution first.
- The certificate must be in **us-east-1**, whichever Region the stack is in.
  CloudFront accepts viewer certificates from no other Region.

## Step 1: Get a certificate in us-east-1

Request a public certificate for the name, or for a wildcard that covers it
(`*.example.com` covers `lma.example.com`), in us-east-1:

```bash
aws acm request-certificate --region us-east-1 \
  --domain-name lma.example.com \
  --validation-method DNS
```

Create the validation CNAME record that ACM lists under `DomainValidationOptions`,
and wait until the certificate is issued:

```bash
aws acm describe-certificate --region us-east-1 \
  --certificate-arn <certificate ARN> \
  --query 'Certificate.Status'
```

The status must be `ISSUED` before you deploy. An imported certificate works too,
as long as it is in us-east-1 and covers the name.

## Step 2: Set the parameters

Set both parameters on a new stack or as an update to an existing one, in the
CloudFormation console or with the LMA CLI:

```bash
lma deploy --stack-name LMA --wait \
  -p WebAppCustomDomainName=lma.example.com \
  -p WebAppCustomDomainCertificateArn=arn:aws:acm:us-east-1:<account id>:certificate/<certificate id>
```

On an update, the CloudFront distribution is updated in place: its
`cloudfront.net` name keeps working throughout and afterwards.

## Step 3: Create the DNS record

The stack output `WebAppCloudFrontDomainName` is the distribution's own domain
name, which the record must point at. It does not change when you set a custom
domain.

With Amazon Route 53, create an alias record. `Z2FDTNDATAQYW2` is the hosted zone
ID that every CloudFront distribution's alias target uses:

```bash
aws route53 change-resource-record-sets --hosted-zone-id <your hosted zone id> \
  --change-batch '{
    "Changes": [{
      "Action": "UPSERT",
      "ResourceRecordSet": {
        "Name": "lma.example.com.",
        "Type": "A",
        "AliasTarget": {
          "HostedZoneId": "Z2FDTNDATAQYW2",
          "DNSName": "<WebAppCloudFrontDomainName>.",
          "EvaluateTargetHealth": false
        }
      }
    }]
  }'
```

Create the same record with `"Type": "AAAA"` as well, since the distribution
serves IPv6. With another DNS provider, create a `CNAME` record from the name to
the `WebAppCloudFrontDomainName` value.

## What uses the custom domain

With a custom domain set, these use it instead of the distribution's domain:

- the `ApplicationCloudfrontEndpoint` stack output (the web UI URL);
- the `ChromeExtensionDownloadUrl` and `DesktopCaptureAppDownloadUrl` outputs, and
  the web UI URL built into the Chrome extension and the Desktop Capture App;
- the web UI URL in the welcome email Cognito sends to users created after the
  update (it comes from `CloudFrontEndpoint` in the LMA settings parameter);
- the meeting links the MCP server's tools return;
- the `OAuthCallbackUrl` output, which the web UI and the OAuth manager use when
  you connect an MCP server that signs in with OAuth;
- the callback and logout URLs of the MCP server's Cognito app client, unless
  `MCPServerCallbackURLs` sets the callback URLs.

These stay as they are:

- the `WebAppCloudFrontDomainName` output, which is the DNS target;
- the distribution's `cloudfront.net` name, which keeps serving the web UI;
- the WebSocket transcriber's endpoint (`LMAWebsocketEndpoint`), which has its
  own CloudFront distribution;
- the Virtual Participant's live view, which connects to the distribution's own
  domain when Virtual Participants run on EC2 or Fargate, and to each MicroVM's
  endpoint when they run on Lambda MicroVMs;
- the Cognito domain the MCP server's OAuth sign-in uses, an `amazoncognito.com`
  name.

The web UI's Content-Security-Policy names its own origin as `'self'`, so it
needs no change for a custom domain.

After setting a custom domain:

- **Tell users the new URL.** Sign-in is per origin: a user signed in on the
  `cloudfront.net` name is signed out on the custom name until they sign in there.
  Connecting an MCP server that signs in with OAuth returns to the custom name,
  so start it from the custom name.
- **Have users download the Chrome extension and the Desktop Capture App again**,
  so that their copy opens the web UI on the custom name.
- **Update `OAuthCallbackUrl` wherever you registered it.** If you connected an
  MCP server that signs in with OAuth, its OAuth provider has the callback URL on
  the old domain; register the new `OAuthCallbackUrl` with it, or the sign-in
  returns an error from the provider.

## Removing the custom domain

Update the stack with both parameters set to empty. The distribution goes back to
the default CloudFront certificate and drops the alternate domain name, and the
emitted URLs go back to the distribution's domain. Then delete the DNS record,
and repeat the steps in the list above for the `cloudfront.net` URL: users
download the extension and the Desktop Capture App again, and you register the
`OAuthCallbackUrl` again where you used it.

Delete the DNS record after the stack update rather than before, so that the
custom name keeps working until the update has completed.

## Troubleshooting

**The parameters page refuses the certificate ARN.** The ARN is not an ACM
certificate in us-east-1. Request or import the certificate in us-east-1.

**The deployment fails with `InvalidViewerCertificate`.** The certificate is not
`ISSUED`, or does not cover `WebAppCustomDomainName` (check its domain name and
subject alternative names).

**The deployment fails with `CNAMEAlreadyExists`.** Another distribution has the
name as an alternate domain name. Remove it there first.

**The custom name does not resolve, or returns a CloudFront error page.** The DNS
record is missing, points somewhere other than `WebAppCloudFrontDomainName`, or
has not propagated yet. `dig lma.example.com` should return the distribution's
addresses.

**The browser reports a certificate error on the custom name.** The DNS record
points at the distribution but the stack update has not completed, or the
parameters were cleared while the record still exists.
