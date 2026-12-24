# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The LMA API served without AppSync: one field per request, as AppSync served it.

The REST dispatcher (``POST /op/<field>`` for signed-in users, ``POST
/iam/op/<field>`` for backends) and the in-process transport of the hot-path
publishers use this package to answer a GraphQL root field exactly as the
AppSync resolver for it does:

* ``identity`` -- the caller's AppSync-shaped identity from what API Gateway
  verified (``username`` is ``cognito:username``, as AppSync set it);
* ``authz`` -- the group floor: the roles of each field from the schema's
  directives (``specs/api_rbac_manifest.json``), refusing an unlisted field;
* ``validation`` -- the arguments against the schema
  (``specs/api_validation_spec.json``);
* ``payloads`` -- the payload a field's resolver Lambda received from its
  request template, and how its response template shaped the result (which
  Lambda and which profile: ``specs/api_routes.json``, read with
  ``specs.routes()``);
* ``ops`` -- Python ports of the DynamoDB, NONE and pipeline resolvers, step by
  step (each step's request and response are held to what AppSync's evaluate API
  produced for the same context, by fixtures in lma-ai-stack/test);
* ``projection`` -- the result reduced to the fields of the return type;
* ``errors`` -- the error body AppSync clients read (``errors[0].message`` and
  ``errorType``), with AppSync's wording for refusals;
* ``dispatcher`` -- the whole request, normalize to respond.

Nothing in this package needs a GraphQL library: the schema is read at build
time by ``scripts/api/generate_api_specs.py`` into the JSON files in ``specs/``.

Status: no function imports this package yet, and no stack deploys the REST
API, its authorizer or the WebSocket API it is written for; AppSync still
serves every field. Those, and the in-process transport for the hot-path
publishers, are added in later changes, which is why this package is held to
AppSync's recorded behaviour field by field before anything switches to it.
"""
