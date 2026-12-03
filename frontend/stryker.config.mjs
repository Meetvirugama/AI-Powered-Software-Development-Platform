/** @type {import('@stryker-mutator/api/core').PartialStrykerOptions} */
export default {
  packageManager: 'npm',
  testRunner: 'vitest',
  vitest: {
    configFile: 'vite.config.ts',
    related: true,
  },
  checkers: ['typescript'],
  tsconfigFile: 'tsconfig.app.json',
  typescriptChecker: {
    prioritizePerformanceOverAccuracy: true,
  },
  coverageAnalysis: 'perTest',
  concurrency: 2,
  timeoutMS: 15000,
  timeoutFactor: 2.5,
  cleanTempDir: 'always',
  reporters: ['clear-text', 'progress', 'json'],
  jsonReporter: {
    fileName: 'reports/mutation/mutation.json',
  },
  mutate: [
    'src/lib/**/*.ts',
    '!src/lib/msw/**',
    '!src/lib/**/*.test.ts',
    'src/services/**/*.ts',
    '!src/services/**/*.test.ts',
    'src/stores/**/*.ts',
    'src/realtime/**/*.ts',
    'src/layouts/ProtectedRoute.tsx',
    'src/pages/AuthCallback.tsx',
  ],
  ignorePatterns: [
    'dist',
    'coverage',
    'reports',
    '.vercel',
  ],
};
