import { defineConfig } from "astro/config";
import starlight from "@astrojs/starlight";
import remarkGithubVideo from "./plugins/remark-github-video.mjs";
import remarkRewriteDocsLinks from "./plugins/remark-rewrite-docs-links.mjs";
import remarkDeploymentNotes from "./plugins/remark-deployment-notes.mjs";

// Applies the deployment chosen with the sidebar switch (src/components/DeploymentSwitch.astro)
// before the page is painted, so the sidebar does not flash unfiltered.
const APPLY_STORED_DEPLOYMENT = `try{var m=localStorage.getItem("lma-docs-deployment");if(m==="cloud"||m==="local")document.documentElement.dataset.lmaDeployment=m}catch(e){}`;

export default defineConfig({
  site: "https://aws-samples.github.io",
  base: "/amazon-transcribe-live-meeting-assistant",
  markdown: {
    remarkPlugins: [remarkGithubVideo, remarkRewriteDocsLinks, remarkDeploymentNotes],
  },
  integrations: [
    starlight({
      title: "LMA",
      description:
        "Live Meeting Assistant — Real-time meeting transcription, AI-powered meeting assistance, and virtual meeting participation on AWS",
      logo: {
        dark: "./src/assets/logo-dark.svg",
        light: "./src/assets/logo-light.svg",
        replacesTitle: false,
      },
      social: [
        {
          icon: "github",
          label: "GitHub",
          href: "https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant",
        },
      ],
      customCss: ["./src/styles/custom.css"],
      head: [{ tag: "script", content: APPLY_STORED_DEPLOYMENT }],
      // The deployment mode: each sidebar link is marked with its page's
      // `deployment` frontmatter, the sidebar has the Cloud | Local | All switch,
      // and each page shows which deployments it applies to.
      routeMiddleware: "./src/routeData.ts",
      components: {
        Sidebar: "./src/components/Sidebar.astro",
        PageTitle: "./src/components/PageTitle.astro",
      },
      sidebar: [
        {
          label: "Overview",
          items: [
            { label: "Welcome", slug: "index" },
            {
              label: "LMA in Action",
              link: "https://aws-samples.github.io/amazon-transcribe-live-meeting-assistant/lma-in-action.html",
              badge: { text: "Tour", variant: "tip" },
            },
          ],
        },
        {
          label: "Getting Started",
          items: [
            { label: "Choose How to Run LMA", slug: "deployment-options" },
            {
              label: "Cloud: Prerequisites & Deployment",
              slug: "prerequisites-and-deployment",
            },
            { label: "Local Deployment (Docker)", slug: "local-deployment" },
            { label: "Local: Distributing to Users", slug: "local-deployment-distribution" },
            { label: "Quick Start Guide", slug: "quick-start-guide" },
            { label: "Demo Videos", slug: "demo-videos" },
          ],
        },
        {
          label: "Core Features",
          items: [
            {
              label: "Transcription & Translation",
              slug: "transcription-and-translation",
            },
            {
              label: "On-demand ASR & Diarization (MicroVM)",
              slug: "microvm-asr",
            },
            { label: "Meeting Assistant", slug: "meeting-assistant" },
            { label: "Meeting Assistant Skills", slug: "meeting-assistant-skills" },
            {
              label: "Transcript Summarization",
              slug: "transcript-summarization",
            },
            { label: "Meeting Agenda", slug: "meeting-agenda" },
            {
              label: "Meeting Context, Labels, Audience and Checklist",
              slug: "meeting-context-and-checklist",
            },
            { label: "Meeting Notifications", slug: "meeting-notifications" },
            { label: "Live Guidance", slug: "live-guidance" },
            { label: "Meeting Whiteboards", slug: "meeting-whiteboards" },
            { label: "Meeting Playbooks", slug: "meeting-playbooks" },
            { label: "Meeting Consent", slug: "meeting-consent" },
            {
              label: "Transcript and Recording Deletion After the Summary",
              slug: "transcript-deletion",
            },
            { label: "Meeting Video and Key Frames", slug: "meeting-video" },
            { label: "Meetings Query Tool", slug: "meetings-query-tool" },
          ],
        },
        {
          label: "Meeting Sources",
          items: [
            { label: "Meeting Sources Overview", slug: "meeting-sources" },
            { label: "Stream Audio/Video", slug: "stream-audio" },
            { label: "Browser Extension", slug: "browser-extension" },
            { label: "Desktop Capture App", slug: "desktop-capture-app" },
            { label: "Virtual Participant", slug: "virtual-participant" },
          ],
        },
        {
          label: "Voice Assistant & Avatar",
          items: [
            { label: "Voice Assistant", slug: "voice-assistant" },
            { label: "Nova Sonic Setup", slug: "nova-sonic-setup" },
            { label: "ElevenLabs Setup", slug: "elevenlabs-setup" },
            { label: "Simli Avatar Setup", slug: "simli-avatar-setup" },
          ],
        },
        {
          label: "MCP Server Integration",
          items: [
            { label: "MCP Servers Overview", slug: "mcp-servers" },
            { label: "Meeting Export", slug: "meeting-export" },
            {
              label: "MCP API Key Auth",
              slug: "mcp-api-key-auth",
            },
            { label: "MCP Tools Reference", slug: "mcp-tools-reference" },
            { label: "Salesforce MCP", slug: "salesforce-mcp-setup" },
            {
              label: "Amazon QuickSuite MCP",
              slug: "amazon-quick-mcp-setup",
            },
            { label: "DeepWiki MCP", slug: "deepwiki-mcp-setup" },
          ],
        },
        {
          label: "Web UI",
          items: [{ label: "Web UI Guide", slug: "web-ui-guide" }],
        },
        {
          label: "Access Control & Security",
          items: [
            {
              label: "User Management",
              slug: "user-management",
            },
            {
              label: "User-Based Access Control",
              slug: "user-based-access-control",
            },
            {
              label: "Infrastructure & Security",
              slug: "infrastructure-and-security",
            },
            {
              label: "Privacy and Data Handling Controls",
              slug: "privacy-and-data-handling",
            },
            {
              label: "Hosting Models",
              slug: "hosting-models",
            },
            {
              label: "Security Scanning (SRT)",
              slug: "security-scanning",
            },
            {
              label: "Security Testing",
              slug: "security-testing",
            },
          ],
        },
        {
          label: "Integration & API",
          items: [
            {
              label: "LMA API: REST and Realtime WebSocket",
              slug: "api-and-realtime",
            },
            {
              label: "WebSocket Streaming API",
              slug: "websocket-streaming-api",
            },
            {
              label: "Embeddable Components",
              slug: "embeddable-components",
            },
            {
              label: "Lambda Hook Functions",
              slug: "lambda-hook-functions",
            },
            {
              label: "AWS Context Integration",
              slug: "aws-context",
            },
            {
              label: "Meeting Lifecycle Events",
              slug: "meeting-events",
            },
            {
              label: "Solution Profile",
              slug: "solution-profile",
            },
          ],
        },
        {
          label: "Administration",
          items: [
            {
              label: "CloudFormation Parameters",
              slug: "cloudformation-parameters",
            },
            {
              label: "Custom Domain for the Web UI",
              slug: "custom-domain",
            },
            {
              label: "Configuration Guide",
              slug: "configuration-guide",
            },
            {
              label: "Unified Configuration Store",
              slug: "configuration-store",
            },
            {
              label: "Stack Updates & Upgrades",
              slug: "stack-updates-and-upgrades",
            },
            {
              label: "Deploying in AWS GovCloud (US)",
              slug: "govcloud-deployment",
            },
            {
              label: "Well-Architected Assessment",
              slug: "well-architected",
            },
            {
              label: "Meeting Cost Estimate",
              slug: "meeting-cost-estimate",
            },
            {
              label: "Monitoring & Alerting",
              slug: "monitoring",
            },
            { label: "Troubleshooting", slug: "troubleshooting" },
            { label: "Cleanup", slug: "cleanup" },
          ],
        },
        {
          label: "Development",
          items: [
            { label: "Developer Guide", slug: "developer-guide" },
            { label: "Deployment Artifacts", slug: "deployment-artifacts" },
            { label: "Local Mode", slug: "local-mode" },
            { label: "LMA CLI Reference", slug: "lma-cli" },
            { label: "LMA SDK Reference", slug: "lma-sdk" },
            { label: "Release Runbook", slug: "release-runbook" },
          ],
        },
        // AUTO-SIDEBAR-START
        {
          label: "New & Uncategorized",
          items: [
            { label: "Amazon Quick Desktop Integration", slug: "amazon-quick-desktop-integration" },
            { label: "Blog Update Proposal", slug: "blog-update-proposal" },
            { label: "Cloudformation Service Role", slug: "cloudformation-service-role" },
            { label: "Dependency Upgrade Validation Runbook", slug: "dependency-upgrade-validation-runbook" },
            { label: "Remote Runner", slug: "remote-runner" },
            { label: "Scheduled Integration Tests", slug: "scheduled-integration-tests" },
            { label: "Teams Acs Sdk", slug: "teams-acs-sdk" },
            { label: "Test Coverage", slug: "test-coverage" },
            { label: "Troubleshooting Agent", slug: "troubleshooting-agent" },
            { label: "Upload Audio", slug: "upload-audio" },
            { label: "Virtual Participant Local Dev", slug: "virtual-participant-local-dev" },
            { label: "Voice Enrollment", slug: "voice-enrollment" },
            { label: "Zoom Credentials And Join Reliability", slug: "zoom-credentials-and-join-reliability" },
            { label: "Zoom Meeting Sdk", slug: "zoom-meeting-sdk" },
          ],
        },
        // AUTO-SIDEBAR-END
      ],
    }),
  ],
  // Disable image optimization for content images (our docs reference ../images/ which are symlinked)
  image: {
    service: {
      entrypoint: "astro/assets/services/noop",
    },
  },
});
