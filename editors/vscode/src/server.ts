export interface ServerSettings {
  serverPath?: string
  pythonPath?: string
}

export interface ServerSpec {
  command: string
  args: string[]
  options: {
    cwd?: string
  }
}

export function createServerOptions(settings: ServerSettings, cwd?: string): ServerSpec {
  const serverPath = settings.serverPath?.trim() ?? ''
  const pythonPath = settings.pythonPath?.trim() || 'python3'
  const options = cwd ? { cwd } : {}

  if (serverPath) {
    return { command: serverPath, args: [], options }
  }

  return {
    command: pythonPath,
    args: ['-P', '-m', 'revl.lsp'],
    options,
  }
}
