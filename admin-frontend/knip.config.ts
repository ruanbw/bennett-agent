import type { KnipConfig } from 'knip'

const config: KnipConfig = {
  ignore: [
    'src/components/ui/**',
  ],
  // 仅被上面忽略的 src/components/ui/** 引用，套件保留故依赖保留
  ignoreDependencies: [
    '@radix-ui/react-popover',
    '@radix-ui/react-radio-group',
    '@radix-ui/react-tabs',
    'input-otp',
    'react-day-picker',
  ],
}

export default config
