import { test, expect, loginThroughForm } from './fixtures'

// 其他用例经 fixtures.login() 直接写入令牌进入工作台；登录表单的成功路径只在这里经过一次。
test('管理员从登录表单登录后进入工作台，主导航可见', async ({ page }) => {
  await loginThroughForm(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await expect(page.getByRole('navigation', { name: '主导航', includeHidden: true }).getByRole('link', { name: '工作台', exact: true, includeHidden: true })).toHaveCount(1)
  expect(await page.evaluate(() => localStorage.getItem('refresh_token'))).toBeTruthy()
})

test('登录表单不提交空凭据', async ({ page }) => {
  await page.goto('/erp/login')
  await expect(page.getByRole('heading', { name: '欢迎登录' })).toBeVisible()
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page).toHaveURL(/login/)
  await expect(page.getByLabel('用户名')).toBeFocused()
})

// The decorative column used to size the page, so common laptop windows needed scrolling to reach 登录.
test('登录页在常见窗口尺寸下完整显示，不需要滚动', async ({ page }, info) => {
  const sizes = info.project.name === 'mobile' ? [[360, 640], [390, 844]] : [[1280, 720], [1440, 900]]
  await page.goto('/erp/login')
  await expect(page.getByRole('heading', { name: '欢迎登录' })).toBeVisible()
  for (const [width, height] of sizes) {
    await page.setViewportSize({ width: width!, height: height! })
    // Resizing reflows asynchronously, so poll instead of sampling the document once.
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollHeight - document.documentElement.clientHeight),
        { message: `${width}x${height} 不应需要纵向滚动` })
      .toBeLessThanOrEqual(1)
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
        { message: `${width}x${height} 不应出现横向滚动` })
      .toBeLessThanOrEqual(1)
    await expect(page.getByRole('button', { name: '登录', exact: true })).toBeInViewport()
    // A shrinking input must not shrink past a usable touch target.
    const inputHeight = await page.getByLabel('密码', { exact: true }).evaluate(el => el.getBoundingClientRect().height)
    expect(inputHeight, `${width}x${height} 密码输入框应保持可点击高度`).toBeGreaterThanOrEqual(44)
  }
})

test('登录成功后记住用户名、延长免登并把验证通过的账号交给浏览器密码管理器', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator.credentials, 'store', {
      value: async (credential: Credential) => {
        document.documentElement.dataset.savedLogin = credential.id
      },
    })
  })
  await loginThroughForm(page, 'admin', 'incorrect-test-password', 401, true)
  await expect(page.locator('html')).not.toHaveAttribute('data-saved-login', 'admin')
  expect(await page.evaluate(() => localStorage.getItem('remembered_username'))).toBeNull()

  const ok = await loginThroughForm(page, 'admin', process.env.E2E_ADMIN_PASSWORD!, 200, true)
  expect(ok.request().postDataJSON()).toMatchObject({ username: 'admin', remember: true })
  await expect(page.locator('html')).toHaveAttribute('data-saved-login', 'admin')
  expect(await page.evaluate(() => localStorage.getItem('remembered_username'))).toBe('admin')

  // 重新打开登录页时自动填回上次记住的用户名；取消勾选后清除记住的用户名并改用普通免登。
  await page.goto('/erp/login')
  await expect(page.getByLabel('用户名', { exact: true })).toHaveValue('admin')
  const plain = await loginThroughForm(page, 'admin', process.env.E2E_ADMIN_PASSWORD!, 200, false)
  expect(plain.request().postDataJSON()).toEqual({ username: 'admin', password: process.env.E2E_ADMIN_PASSWORD! })
  expect(await page.evaluate(() => localStorage.getItem('remembered_username'))).toBeNull()
})
