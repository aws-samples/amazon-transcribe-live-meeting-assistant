# DynamoDB Local, the local deployment's tables (docs/local-deployment.md).
# The official image (linux/amd64 and linux/arm64), with the data directory made
# in the image so the named volume mounted there belongs to its user.
FROM public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local:3.3.2
USER root
RUN mkdir -p /home/dynamodblocal/data && chown dynamodblocal:dynamodblocal /home/dynamodblocal/data
USER dynamodblocal
CMD ["-jar", "DynamoDBLocal.jar", "-sharedDb", "-dbPath", "/home/dynamodblocal/data"]
