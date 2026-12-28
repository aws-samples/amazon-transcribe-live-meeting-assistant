import { defineCollection, z } from "astro:content";
import { docsLoader } from "@astrojs/starlight/loaders";
import { docsSchema } from "@astrojs/starlight/schema";

/**
 * Which deployments a page applies to: `cloud` (the CloudFormation stack, including
 * its AWS GovCloud (US) variant) and `local` (`make local-up`, Docker on one
 * computer). Every page must declare it; lma-ai-stack/test/test_docs_deployment_frontmatter.py
 * checks that, with its one listed exception, which is why it is optional here. See
 * docs/deployment-options.md. The site shows it as the "Applies to" badge and
 * filters the sidebar by it (src/routeData.ts); a page without it is listed in
 * every mode.
 */
export const DEPLOYMENTS = ["cloud", "local"] as const;

export const collections = {
  docs: defineCollection({
    loader: docsLoader(),
    schema: docsSchema({
      extend: z.object({
        deployment: z
          .array(z.enum(DEPLOYMENTS))
          .min(1)
          .refine((modes) => new Set(modes).size === modes.length, "list each deployment once")
          .optional(),
      }),
    }),
  }),
  // Explicitly define lma-ai-stack to prevent Astro auto-discovery warning.
  // This directory only contains symlinked images (no docs) — used for
  // ../lma-ai-stack/images/ relative paths in content files.
  "lma-ai-stack": defineCollection({
    loader: () => [],
    schema: z.object({}),
  }),
};
