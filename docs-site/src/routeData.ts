/**
 * Starlight route middleware: marks each sidebar link with the deployments its
 * page applies to, from the page's `deployment` frontmatter.
 *
 * Each link gets `data-deployment="cloud"`, `"local"` or `"cloud local"`. A link
 * that is not a docs page (the LMA in Action tour, which is a standalone HTML page)
 * applies to both. The mode switch (src/components/DeploymentSwitch.astro) sets
 * `data-lma-deployment` on the <html> element, and src/styles/custom.css hides the
 * links (and groups left empty) that do not apply to the chosen deployment. With no
 * choice, or without JavaScript, nothing is hidden.
 */
import { defineRouteMiddleware } from "@astrojs/starlight/route-data";
import { getCollection } from "astro:content";

type SidebarEntry = {
  type: "link" | "group";
  href?: string;
  attrs?: Record<string, unknown>;
  entries?: SidebarEntry[];
};

const BOTH = "cloud local";
let deploymentsById: Promise<Map<string, string>> | undefined;

function loadDeployments(): Promise<Map<string, string>> {
  // Read once per build; under `astro dev`, on every request, so a frontmatter edit shows.
  if (import.meta.env.DEV) deploymentsById = undefined;
  deploymentsById ??= getCollection("docs").then(
    (entries) => new Map(entries.map((entry) => [entry.id, (entry.data.deployment ?? []).join(" ")])),
  );
  return deploymentsById;
}

/** The docs entry id a sidebar href points to, or undefined for another link. */
export function idOfHref(href: string, base: string): string | undefined {
  const prefix = base.endsWith("/") ? base : `${base}/`;
  if (!href.startsWith(prefix)) return undefined;
  const path = href.slice(prefix.length).replace(/[#?].*$/, "").replace(/\/+$/, "");
  if (path.includes(".")) return undefined; // a file such as lma-in-action.html
  return path === "" ? "index" : path.toLowerCase();
}

function mark(entries: SidebarEntry[], deployments: Map<string, string>, base: string): void {
  for (const entry of entries) {
    if (entry.type === "group") {
      mark(entry.entries ?? [], deployments, base);
      continue;
    }
    const id = entry.href ? idOfHref(entry.href, base) : undefined;
    const modes = (id && deployments.get(id)) || BOTH;
    entry.attrs = { ...entry.attrs, "data-deployment": modes };
  }
}

export const onRequest = defineRouteMiddleware(async (context) => {
  const route = context.locals.starlightRoute;
  const deployments = await loadDeployments();
  mark(route.sidebar as SidebarEntry[], deployments, import.meta.env.BASE_URL);
});
