# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Publish operations namespace — thin wrapper over _core.publish."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from lma_sdk._core.publish import (
    STACK_NAMES,
    Publisher,
    check_prerequisites,
    chrome_extension_version,
)
from lma_sdk.models.publish import PublishConfig, PublishResult

if TYPE_CHECKING:
    from lma_sdk.client import LMAClient

# ``chrome_extension_version`` is public: the browser extension's tests stage the
# extension with the manifest ``version`` a publish writes, and import it from here.
__all__ = ["PublishOperations", "chrome_extension_version"]


class PublishOperations:
    """Publish operations accessible via ``client.publish``."""

    def __init__(self, client: LMAClient) -> None:
        self._publisher = Publisher(client)

    @staticmethod
    def available_stacks() -> list[str]:
        """Return list of publishable stack names.

        Returns:
            List of stack name strings.

        Example::

            for name in client.publish.available_stacks():
                print(name)
        """
        return list(STACK_NAMES)

    @staticmethod
    def check_prerequisites() -> list[str]:
        """Check if all publish prerequisites are met.

        Returns:
            List of error messages (empty if all OK).

        Example::

            errors = client.publish.check_prerequisites()
            if errors:
                for e in errors:
                    print(f"Missing: {e}")
        """
        from lma_sdk._core import remote_image_builder
        from lma_sdk.exceptions import LMAValidationError

        try:
            mode = remote_image_builder.resolve_mode()
        except remote_image_builder.RemoteBuildError as error:
            raise LMAValidationError(str(error)) from error
        return check_prerequisites(mode)

    def publish(
        self,
        bucket_basename: str,
        prefix: str,
        region: str,
        public: bool = False,
        project_dir: str = ".",
        version: str = "",
        stacks: list[str] | None = None,
        force: bool = False,
        allow_untracked: bool = False,
        progress_callback: Callable[[str, str], None] | None = None,
        image_builder: str | None = None,
        govcloud: bool = False,
    ) -> PublishResult:
        """Publish LMA artifacts to S3.

        This is the Python equivalent of ``publish.sh``. It builds and uploads
        all stack artifacts to S3, ready for CloudFormation deployment.

        Args:
            bucket_basename: S3 bucket base name (region is appended).
            prefix: S3 key prefix for artifacts.
            region: AWS region.
            public: Set public-read ACLs on artifacts.
            project_dir: Path to LMA project root (default: cwd).
            version: Version override (default: read from VERSION file).
            stacks: List of specific stacks to publish (default: all).
            force: Skip change detection and publish all.
            allow_untracked: Skip the git preflight check and let the publish
                proceed even if a BUILD_SCRIPT stack contains untracked files.
                Untracked files will still be silently dropped from the source
                bundle; use at your own risk.
            progress_callback: Optional callback(stack_name, message).
            image_builder: Where the container images are built: ``auto`` (local
                Docker with buildx; AWS CodeBuild in the publishing account only
                on a host where Docker is not installed; an installed Docker that
                cannot build is an error), ``local`` or ``remote``. Default:
                ``LMA_IMAGE_BUILDER``, then ``auto``.
            govcloud: Also produce the AWS GovCloud (US) templates
                (``lma-main-govcloud.yaml``; ``PublishResult.govcloud_template_url``),
                transformed and linted for us-gov-west-1. Always on in a GovCloud
                Region; us-gov-east-1 is refused.

        Returns:
            PublishResult with per-stack outcomes and deployment URLs.

        Example::

            result = client.publish.publish(
                bucket_basename="my-lma-artifacts",
                prefix="lma",
                region="us-east-1",
            )
            print(f"Template URL: {result.template_url}")
            print(f"Console URL: {result.console_url}")
        """
        config = PublishConfig(
            bucket_basename=bucket_basename,
            prefix=prefix,
            region=region,
            public=public,
            project_dir=project_dir,
            version=version,
            stacks=stacks,
            force=force,
            allow_untracked=allow_untracked,
            image_builder=image_builder,
            govcloud=govcloud,
        )
        return self._publisher.publish(config, progress_callback)
