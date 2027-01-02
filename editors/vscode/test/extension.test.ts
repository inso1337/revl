import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import { createServerOptions } from '../src/server'

test('launches the Python reference server by default', () => {
  assert.deepEqual(createServerOptions({}), {
    command: 'python3',
    args: ['-P', '-m', 'revl.lsp'],
    options: {},
  })
})

test('uses the configured Python interpreter and workspace', () => {
  assert.deepEqual(createServerOptions({ pythonPath: ' /usr/bin/python3 ' }, '/work'), {
    command: '/usr/bin/python3',
    args: ['-P', '-m', 'revl.lsp'],
    options: { cwd: '/work' },
  })
})

test('prefers the native server binary', () => {
  assert.deepEqual(createServerOptions({
    serverPath: ' /opt/revl/bin/revl-lsp ',
    pythonPath: '/usr/bin/python3',
  }, '/work'), {
    command: '/opt/revl/bin/revl-lsp',
    args: [],
    options: { cwd: '/work' },
  })
})

test('falls back to Python when the native path is blank', () => {
  assert.deepEqual(createServerOptions({ serverPath: '   ' }), {
    command: 'python3',
    args: ['-P', '-m', 'revl.lsp'],
    options: {},
  })
})

test('manifest declares the Revl language and machine-scoped executables', () => {
  const manifest = JSON.parse(readFileSync(join(__dirname, '../../package.json'), 'utf8'))

  assert.equal(manifest.main, './out/src/extension.js')
  assert.equal(manifest.dependencies['vscode-languageclient'], '12.0.0')
  assert.deepEqual(manifest.activationEvents, ['onLanguage:revl'])
  assert.deepEqual(manifest.contributes.languages[0].extensions, ['.rvl'])
  assert.equal(manifest.contributes.configuration.properties['revl.lsp.serverPath'].scope, 'machine')
  assert.equal(manifest.contributes.configuration.properties['revl.lsp.pythonPath'].scope, 'machine')
})
