/**
 * Remark plugin that renders the deployment notes of the docs as Starlight asides.
 *
 * A page that applies to both deployments (`deployment: [cloud, local]` in its
 * frontmatter) and behaves differently in one of them says how in a container
 * directive:
 *
 *   :::local
 *   In a local deployment, the assistant cannot search a knowledge base ...
 *   :::
 *
 * `:::cloud` is the same for a note about the cloud deployment. Each is rendered
 * as an aside titled "In a local deployment" (or "In a cloud deployment"), with
 * Starlight's aside styles, a class of its own and a `data-deployment` attribute
 * that the site's CSS uses to mark it. The body is written so that it reads on its
 * own where the directive is not rendered (GitHub shows the `:::local` line as
 * text), so it starts with "In a local deployment, ...".
 *
 * Starlight's own aside plugin handles only note, tip, caution and danger, and its
 * directive restoration touches only text and leaf directives, so these container
 * directives reach this plugin intact whatever order the plugins run in.
 * `lma-ai-stack/test/test_docs_deployment_frontmatter.py` checks that every
 * directive in docs/ is one of these two and is closed.
 */
import { visit } from "unist-util-visit";

export const DEPLOYMENT_NOTES = {
  local: "In a local deployment",
  cloud: "In a cloud deployment",
};

/** An mdast node rendered as the given element (the way Starlight builds asides). */
function element(tagName, properties, children) {
  return {
    type: "paragraph",
    data: { hName: tagName, hProperties: properties },
    children,
  };
}

export default function remarkDeploymentNotes() {
  return (tree) => {
    visit(tree, "containerDirective", (node, index, parent) => {
      if (!parent || index === undefined) return;
      const title = DEPLOYMENT_NOTES[node.name];
      if (!title) return;
      parent.children[index] = element(
        "aside",
        {
          "aria-label": title,
          className: [
            "starlight-aside",
            "starlight-aside--note",
            "lma-deployment-note",
            `lma-deployment-note--${node.name}`,
          ],
          "data-deployment": node.name,
        },
        [
          element("p", { className: ["starlight-aside__title"], "aria-hidden": "true" }, [
            { type: "text", value: title },
          ]),
          element("div", { className: ["starlight-aside__content"] }, node.children),
        ],
      );
    });
  };
}
