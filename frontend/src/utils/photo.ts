// 手机照片常有 5–10 MB：发去识别前缩到长边 2200 像素。原图另作附件保存，不受影响。
const LIMIT = 1.5 * 1024 * 1024
const EDGE = 2200

export async function shrinkPhoto(file: File): Promise<File> {
  if (!file.type.startsWith('image/') || (file.size <= LIMIT && ['image/jpeg', 'image/png'].includes(file.type))) return file
  try {
    const image = await createImageBitmap(file, { imageOrientation: 'from-image' })
    const scale = Math.min(1, EDGE / Math.max(image.width, image.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.round(image.width * scale)
    canvas.height = Math.round(image.height * scale)
    canvas.getContext('2d')!.drawImage(image, 0, 0, canvas.width, canvas.height)
    const blob = await new Promise<Blob | null>(done => canvas.toBlob(done, 'image/jpeg', 0.88))
    return blob ? new File([blob], file.name.replace(/\.[^.]+$/, '') + '.jpg', { type: 'image/jpeg' }) : file
  } catch {
    // 浏览器打不开的图片原样上传，由服务端说明原因。
    return file
  }
}
