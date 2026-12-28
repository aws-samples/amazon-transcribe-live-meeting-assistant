# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Publish-related data models."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class StackPackageType(str, Enum):
    """How a stack is packaged during publish."""

    ZIP_AND_UPLOAD = "zip_and_upload"
    ZIP_WITH_TOKEN_REPLACE = "zip_with_token_replace"
    # Like ZIP_WITH_TOKEN_REPLACE, but the source tree to zip lives in a separate
    # directory from the stack's template (source_dir), and the whole tree is
    # version-tokenized. Used by lma-desktop-capture-app-stack, whose downloadable
    # source is the native app under experiments/, not co-located with template.
    ZIP_APP_SRC_WITH_TOKEN_REPLACE = "zip_app_src_with_token_replace"
    CFN_PACKAGE = "cfn_package"
    DELEGATE_SCRIPT = "delegate_script"
    BUILD_SCRIPT = "build_script"
    HASH_AND_PACKAGE = "hash_and_package"
    # Zips source/ rooted at source/ (CreateMicrovmImage needs the Dockerfile at
    # the zip ROOT) plus one deployment package per Lambda under
    # lambda_functions/. Used by lma-asr-microvm-stack.
    ASR_MICROVM = "asr_microvm"
    # A plain template whose task definition runs a container image the publish
    # builds; the image is uploaded as an OCI layout and the template is stamped
    # with its digest. Used by lma-websocket-transcriber-stack.
    CONTAINER_IMAGE = "container_image"
    # lma-ai-stack: its Python Lambda functions are built as container images and
    # zips (lambda_build.py), its templates stamped and `sam package`d.
    AI_STACK = "ai_stack"
    # A plain template whose Python functions (Code) and layers (Content) are local
    # directories, each built as a zip (lambda_build.discover_template_zips) and
    # packaged with `aws cloudformation package`. Used by
    # lma-meetingassist-setup-stack.
    LAMBDA_ZIPS = "lambda_zips"


class StackDefinition(BaseModel):
    """Definition of a stack for publishing."""

    name: str
    package_type: StackPackageType
    template_file: str = "template.yaml"
    source_dir: str = "."
    deployment_subdir: str | None = None
    delegate_script: str | None = None
    build_script: str | None = None
    hash_source_dir: str | None = None
    hash_template_field: str = "source_hash"
    s3_template_path: str | None = None
    supports_change_detection: bool = True
    # Directories outside the stack's own (relative to the project root) whose
    # contents its artifacts include, so that a change there is a change too.
    extra_hash_dirs: tuple[str, ...] = ()


class PublishConfig(BaseModel):
    """Configuration for a publish operation."""

    bucket_basename: str
    prefix: str
    region: str
    public: bool = False
    project_dir: str = "."
    version: str = ""
    stacks: list[str] | None = None  # None = all stacks
    force: bool = False  # Skip change detection
    # When True, proceed even if there are untracked files inside BUILD_SCRIPT
    # stack directories. Default is False so publishes fail fast when new source
    # files haven't been `git add`-ed — those files would otherwise be silently
    # excluded from the build zip (the lma-ai-stack Makefile uses `git ls-files`
    # to assemble the source bundle).
    allow_untracked: bool = False
    # Where the container images are built: "auto" (local Docker with buildx; AWS
    # CodeBuild in the publishing account only on a host where Docker is not
    # installed; an installed Docker that cannot build is an error), "local" or
    # "remote".
    # None reads LMA_IMAGE_BUILDER, then "auto".
    image_builder: str | None = None
    # Also produce the AWS GovCloud (US) templates (lma-main-govcloud.yaml and
    # their nested copies under <version>/govcloud/), transformed and linted for
    # us-gov-west-1. Switched on for every us-gov- Region whatever this says.
    govcloud: bool = False


class StackPublishResult(BaseModel):
    """Result of publishing a single stack."""

    stack_name: str
    success: bool = True
    skipped: bool = False
    message: str = ""
    s3_template_url: str = ""
    duration_seconds: float = 0.0


class PublishResult(BaseModel):
    """Result of the full publish operation."""

    success: bool = True
    bucket: str = ""
    prefix: str = ""
    region: str = ""
    version: str = ""
    template_url: str = ""
    console_url: str = ""
    cli_deploy_command: str = ""
    stack_results: list[StackPublishResult] = Field(default_factory=list)
    duration_seconds: float = 0.0
    message: str = ""
    # Set by a GovCloud publish: the main template to deploy in AWS GovCloud
    # (US), and what the transform changed.
    govcloud_template_url: str = ""
    govcloud_summary: list[str] = Field(default_factory=list)
