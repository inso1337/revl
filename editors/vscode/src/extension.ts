import * as vscode from 'vscode'
import { LanguageClient } from 'vscode-languageclient/node'
import type { LanguageClientOptions, ServerOptions } from 'vscode-languageclient/node'
import { createServerOptions } from './server'

let client: LanguageClient | undefined

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  const settings = vscode.workspace.getConfiguration('revl.lsp')
  const cwd = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath
  const serverOptions: ServerOptions = createServerOptions({
    serverPath: settings.get<string>('serverPath'),
    pythonPath: settings.get<string>('pythonPath'),
  }, cwd)
  const clientOptions: LanguageClientOptions = {
    documentSelector: [{ scheme: 'file', language: 'revl' }],
  }

  client = new LanguageClient('revl-lsp', 'Revl Language Server', serverOptions, clientOptions)
  context.subscriptions.push(client)
  await client.start()
}

export async function deactivate(): Promise<void> {
  await client?.stop()
  client = undefined
}
