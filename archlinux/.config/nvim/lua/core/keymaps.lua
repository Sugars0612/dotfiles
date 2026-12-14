-- 主键 类似tmux的(Prefix) 设置为空格
vim.g.mapleader = " "

local keymap = vim.keymap

----- 插入模式 -----
keymap.set("i", "qi", "<ESC>")

-- 视觉模式
-- keymap.set("v", "J", ">+1<CR>gv=gv")


----- 正常模式 -----
-- 窗口
keymap.set("n", "<leader>sv", "<C-w>v")
keymap.set("n", "<leader>sh", "<C-w>h")

-- 取消高亮
keymap.set("n", "<leader>nh", ":nohl<CR>")

-- 系统剪切板和neovim互通操作
vim.keymap.set({ "n", "x"}, "<leader>y", '"+y')
vim.keymap.set({ "n", "x" }, "<leader>p", '"+p')
vim.keymap.set({ "n", "x" }, "<leader>P", '"+P')
