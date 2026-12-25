// 拖进来或选中的一批文件：文件夹逐层展开，只留能识别的种类。
export const READABLE = ['.jpg', '.jpeg', '.png', '.pdf', '.xlsx', '.xls', '.csv', '.docx', '.ofd', '.txt']
export const MOST = 200
const known = (name: string) => READABLE.some(end => name.toLowerCase().endsWith(end))

export function sort(files: File[]): { files: File[]; skipped: string[] } {
  // 系统自己生成的隐藏文件和 Office 临时文件不提。
  const real = files.filter(file => !/^(\.|~\$)|^(Thumbs\.db|desktop\.ini)$/i.test(file.name))
  const good = real.filter(file => known(file.name))
  return { files: good.slice(0, MOST), skipped: [...real.filter(file => !known(file.name)).map(file => file.name), ...good.slice(MOST).map(file => file.name)] }
}

export async function dropped(data: DataTransfer | null): Promise<File[]> {
  if (!data) return []
  // 条目要在事件里同步取出，之后浏览器就清空了。
  const entries = [...(data.items || [])].map(item => item.webkitGetAsEntry?.()).filter(Boolean) as FileSystemEntry[]
  if (!entries.length) return [...data.files]
  const found: File[] = []
  const walk = async (entry: FileSystemEntry) => {
    if (found.length > MOST * 5) return
    if (entry.isFile) { found.push(await new Promise<File>((resolve, reject) => (entry as FileSystemFileEntry).file(resolve, reject))); return }
    const reader = (entry as FileSystemDirectoryEntry).createReader()
    // 一次最多给 100 个，要读到空为止。
    for (;;) {
      const batch = await new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject))
      if (!batch.length) break
      for (const child of batch) await walk(child)
    }
  }
  for (const entry of entries) await walk(entry)
  return found
}
