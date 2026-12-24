# Amazon Transcribe Live Meeting Analytics (LMA) Sample Solution

See main project [README](../README.md). The AISTACK is a nested stack in the overall LMA solution, originally dincluded as part of the companion Live Call Analytics (LCA) solution, and adapted for LMA.

## Building distributable for customization

### Requirements

This AISTACK project is developed and tested on Amazon Linux 2 using AWS Cloud9. These
are the minimum requirements for building the solution:

- [AWS CLI](https://aws.amazon.com/cli/)
- SAM CLI 1.49 or higher - [Install the SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/serverless-sam-cli-install.html)
- [Python 3 installed](https://www.python.org/downloads/)
- Docker - [Install Docker community edition](https://hub.docker.com/search/?type=edition&offering=community)

### Build and S3 staging steps

The AI stack is published with the rest of LMA by `lma publish` (or `lma deploy
--from-code`), which builds its Lambda functions as container images and zips and
packages its templates; see [Deployment Artifacts](../docs/deployment-artifacts.md).
From the repository root:

```
lma publish --bucket-basename <bucket base name> --prefix <prefix> --region <region>
```

* Get the link of the solution template uploaded to your Amazon S3 bucket (in the output of the previous command).
* Deploy the solution to your account by launching a new AWS CloudFormation stack using the link of the solution template in Amazon S3.
