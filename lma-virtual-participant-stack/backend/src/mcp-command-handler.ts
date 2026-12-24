import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { DynamoCommandStore, VpCommandQueue, type CommandStore, type VpCommand } from './vp-command-queue.js';
import { createLogger } from './logger.js';

const log = createLogger('mcp-command-handler');

/** The table the meeting assistant queues browser commands in. */
export const COMMAND_TABLE_ENV = 'REALTIME_TABLE';

/**
 * MCP Command Handler for Virtual Participant
 *
 * Holds the MCP client connection to Chrome DevTools and runs the browser
 * commands the meeting assistant's control_vp_browser tool queues for this
 * meeting (vp-command-queue.ts reads the queue every half second). Commands are
 * fire and forget: the tool has already answered the person asking when it
 * queued the command, so the outcome is only logged here.
 */
export class MCPCommandHandler {
    private vpId: string;
    private callId: string;
    private mcpClient: Client | null = null;
    private readonly commandTable: string;
    private readonly store: CommandStore | undefined;
    private queue: VpCommandQueue | null = null;
    private isRunning: boolean = false;
    private availableTools: any[] = [];

    constructor(vpId: string, callId: string, options: { store?: CommandStore; commandTable?: string } = {}) {
        this.vpId = vpId;
        this.callId = callId;
        this.commandTable = options.commandTable ?? process.env[COMMAND_TABLE_ENV] ?? '';
        this.store = options.store;
        if (!this.commandTable && !this.store) {
            log.warn(`${COMMAND_TABLE_ENV} not configured - MCP command handler disabled`);
        }
    }

    /** Whether a command queue is configured for this task. */
    isConfigured(): boolean {
        return Boolean(this.commandTable || this.store);
    }

    /**
     * Start the MCP command handler: connect the MCP client to Chrome DevTools,
     * then start reading this meeting's command queue.
     */
    async start(): Promise<void> {
        if (!this.isConfigured()) {
            log.info('Browser command queue not configured - skipping MCP handler');
            return;
        }

        log.info('Starting MCP command handler...');
        await this.initializeMCP();
        this.startQueue();
        this.isRunning = true;
        log.info(`MCP command handler ready: VP ${this.vpId}, ${this.availableTools.length} tools`);
    }

    /** Start reading the queue (also used by tests, with an MCP client already set). */
    startQueue(): VpCommandQueue {
        this.queue = new VpCommandQueue({
            callId: this.callId,
            store: this.store ?? new DynamoCommandStore(this.commandTable),
            handle: (command) => this.handleCommand(command),
        });
        this.queue.start();
        log.info(`Reading browser commands from ${this.queue.name}`);
        return this.queue;
    }

    /** For tests: the MCP client commands are run with. */
    setMcpClient(client: Pick<Client, 'callTool' | 'close'>): void {
        this.mcpClient = client as Client;
    }

    /**
     * Initialize MCP client connection to Chrome DevTools
     * Uses stdio transport to spawn chrome-devtools-mcp as a child process
     */
    private async initializeMCP(): Promise<void> {
        log.info('Initializing MCP client connection to Chrome DevTools...');
        
        try {
            // Create stdio transport to chrome-devtools-mcp
            const transport = new StdioClientTransport({
                command: 'npx',
                args: [
                    '-y',
                    'chrome-devtools-mcp@latest',
                    '--browserUrl=http://127.0.0.1:9222',
                    '--headless=false'
                ]
            });
            
            // Create MCP client
            this.mcpClient = new Client({
                name: 'lma-vp-appsync',
                version: '1.0.0'
            }, {
                capabilities: {}
            });
            
            // Connect to MCP server
            await this.mcpClient.connect(transport);
            log.info('✓ MCP client connected to Chrome DevTools');
            
            // Get available tools
            const toolsList = await this.mcpClient.listTools();
            this.availableTools = toolsList.tools || [];
            log.info(`✓ Retrieved ${this.availableTools.length} MCP tools`);
            
        } catch (error) {
            log.error('Failed to initialize MCP client:', error);
            throw error;
        }
    }
    
    /** Run one queued command with the MCP client; the outcome is logged. */
    async handleCommand(command: VpCommand): Promise<void> {
        const startTime = Date.now();
        const { commandId, toolName, arguments: args } = command;
        try {
            const toolArgs = typeof args === 'string' ? JSON.parse(args) : args ?? {};
            if (!this.mcpClient) {
                throw new Error('MCP client not initialized');
            }
            log.info(`Executing MCP tool ${toolName} (command ${commandId})`);
            await this.mcpClient.callTool({ name: toolName, arguments: toolArgs });
            log.info(`MCP tool ${toolName} completed in ${Date.now() - startTime}ms`);
        } catch (error) {
            log.error(`MCP tool ${toolName} (command ${commandId}) failed after ${Date.now() - startTime}ms:`, error);
        }
    }

    /**
     * Stop the MCP command handler
     * Cleans up subscriptions and closes MCP client
     */
    async stop(): Promise<void> {
        this.isRunning = false;
        
        if (this.queue) {
            this.queue.stop();
            this.queue = null;
        }
        
        if (this.mcpClient) {
            await this.mcpClient.close();
            this.mcpClient = null;
        }
        
        log.info('✓ MCP command handler stopped');
    }
    
    /**
     * Get the list of available MCP tools
     */
    getAvailableTools(): any[] {
        return this.availableTools;
    }
    
    /**
     * Check if the handler is running
     */
    isActive(): boolean {
        return this.isRunning && this.mcpClient !== null;
    }
}