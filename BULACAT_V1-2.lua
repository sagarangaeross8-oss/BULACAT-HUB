```lua
-- Steal An Egg | Auto Steal
-- Executor agnostic | UI + Logo included

local Players = game:GetService("Players")
local RunService = game:GetService("RunService")
local TweenService = game:GetService("TweenService")
local lp = Players.LocalPlayer
local cam = workspace.CurrentCamera

-- DESTROY OLD
pcall(function()
    game:GetService("CoreGui"):FindFirstChild("SAE_UI"):Destroy()
end)

-- UI BUILD
local ScreenGui = Instance.new("ScreenGui")
ScreenGui.Name = "SAE_UI"
ScreenGui.ResetOnSpawn = false
ScreenGui.ZIndexBehavior = Enum.ZIndexBehavior.Sibling
pcall(function() ScreenGui.Parent = game:GetService("CoreGui") end)
if not ScreenGui.Parent then ScreenGui.Parent = lp.PlayerGui end

local Main = Instance.new("Frame")
Main.Name = "Main"
Main.Size = UDim2.new(0, 220, 0, 130)
Main.Position = UDim2.new(0, 20, 0.5, -65)
Main.BackgroundColor3 = Color3.fromRGB(18, 18, 24)
Main.BorderSizePixel = 0
Main.Active = true
Main.Draggable = true
Main.Parent = ScreenGui

-- rounded corners
local corner = Instance.new("UICorner")
corner.CornerRadius = UDim.new(0, 10)
corner.Parent = Main

-- stroke
local stroke = Instance.new("UIStroke")
stroke.Color = Color3.fromRGB(255, 180, 0)
stroke.Thickness = 1.5
stroke.Parent = Main

-- LOGO / TITLE BAR
local TitleBar = Instance.new("Frame")
TitleBar.Size = UDim2.new(1, 0, 0, 36)
TitleBar.BackgroundColor3 = Color3.fromRGB(255, 180, 0)
TitleBar.BorderSizePixel = 0
TitleBar.Parent = Main

local TitleCorner = Instance.new("UICorner")
TitleCorner.CornerRadius = UDim.new(0, 10)
TitleCorner.Parent = TitleBar

-- fix bottom corners of title
local TitleFix = Instance.new("Frame")
TitleFix.Size = UDim2.new(1, 0, 0.5, 0)
TitleFix.Position = UDim2.new(0, 0, 0.5, 0)
TitleFix.BackgroundColor3 = Color3.fromRGB(255, 180, 0)
TitleFix.BorderSizePixel = 0
TitleFix.Parent = TitleBar

-- egg logo (text emoji as logo)
local Logo = Instance.new("TextLabel")
Logo.Size = UDim2.new(0, 30, 1, 0)
Logo.Position = UDim2.new(0, 6, 0, 0)
Logo.BackgroundTransparency = 1
Logo.Text = "🥚"
Logo.TextScaled = true
Logo.Parent = TitleBar

local Title = Instance.new("TextLabel")
Title.Size = UDim2.new(1, -40, 1, 0)
Title.Position = UDim2.new(0, 38, 0, 0)
Title.BackgroundTransparency = 1
Title.Text = "STEAL AN EGG"
Title.TextColor3 = Color3.fromRGB(18, 18, 24)
Title.TextScaled = false
Title.TextSize = 14
Title.Font = Enum.Font.GothamBold
Title.TextXAlignment = Enum.TextXAlignment.Left
Title.Parent = TitleBar

-- STATUS LABEL
local Status = Instance.new("TextLabel")
Status.Size = UDim2.new(1, -16, 0, 20)
Status.Position = UDim2.new(0, 8, 0, 44)
Status.BackgroundTransparency = 1
Status.Text = "● idle"
Status.TextColor3 = Color3.fromRGB(160, 160, 160)
Status.TextSize = 12
Status.Font = Enum.Font.Gotham
Status.TextXAlignment = Enum.TextXAlignment.Left
Status.Parent = Main

local function setStatus(txt, color)
    Status.Text = "● " .. txt
    Status.TextColor3 = color or Color3.fromRGB(160, 160, 160)
end

-- TOGGLE BUTTON
local Toggle = Instance.new("TextButton")
Toggle.Size = UDim2.new(1, -16, 0, 32)
Toggle.Position = UDim2.new(0, 8, 0, 72)
Toggle.BackgroundColor3 = Color3.fromRGB(255, 180, 0)
Toggle.Text = "AUTO STEAL: OFF"
Toggle.TextColor3 = Color3.fromRGB(18, 18, 24)
Toggle.TextSize = 13
Toggle.Font = Enum.Font.GothamBold
Toggle.BorderSizePixel = 0
Toggle.Parent = Main

local ToggleCorner = Instance.new("UICorner")
ToggleCorner.CornerRadius = UDim.new(0, 8)
ToggleCorner.Parent = Toggle

-- CREDIT
local Credit = Instance.new("TextLabel")
Credit.Size = UDim2.new(1, 0, 0, 16)
Credit.Position = UDim2.new(0, 0, 1, -18)
Credit.BackgroundTransparency = 1
Credit.Text = "discord.gg/9uAdT7ckdf"
Credit.TextColor3 = Color3.fromRGB(80, 80, 80)
Credit.TextSize = 10
Credit.Font = Enum.Font.Gotham
Credit.TextXAlignment = Enum.TextXAlignment.Center
Credit.Parent = Main

-- LOGIC
local active = false
local lastScan = 0

local function getRoot()
    local c = lp.Character
    return c and c:FindFirstChild("HumanoidRootPart")
end

local function tpTo(pos)
    local r = getRoot()
    if r then r.CFrame = CFrame.new(pos + Vector3.new(0, 3, 0)) end
end

local function findEggs()
    local eggs = {}
    for _, obj in ipairs(workspace:GetDescendants()) do
        if obj.Name:lower():find("egg")
            and (obj:IsA("BasePart") or obj:IsA("Model"))
            and not obj:IsDescendantOf(lp.Character or Instance.new("Folder")) then
            table.insert(eggs, obj)
        end
    end
    return eggs
end

local function collectEgg(egg)
    local root = getRoot()
    if not root then return end
    local part = egg:IsA("Model") and (egg.PrimaryPart or egg:FindFirstChildOfClass("BasePart")) or egg
    if not part then return end
    tpTo(part.Position)
    task.wait(0.08)
    pcall(function()
        firetouchinterest(root, part, 0)
        task.wait(0.05)
        firetouchinterest(root, part, 1)
    end)
    pcall(function()
        for _, v in ipairs(egg:GetDescendants()) do
            if v:IsA("RemoteEvent") then v:FireServer() end
        end
    end)
end

-- TOGGLE
Toggle.MouseButton1Click:Connect(function()
    active = not active
    if active then
        Toggle.Text = "AUTO STEAL: ON"
        Toggle.BackgroundColor3 = Color3.fromRGB(80, 220, 80)
        setStatus("stealing eggs...", Color3.fromRGB(80, 220, 80))
    else
        Toggle.Text = "AUTO STEAL: OFF"
        Toggle.BackgroundColor3 = Color3.fromRGB(255, 180, 0)
        setStatus("idle", Color3.fromRGB(160, 160, 160))
    end
end)

-- MAIN LOOP
RunService.RenderStepped:Connect(function()
    if not active then return end
    if tick() - lastScan < 0.3 then return end
    lastScan = tick()

    local eggs = findEggs()
    if #eggs == 0 then
        setStatus("no eggs found", Color3.fromRGB(255, 100, 100))
        return
    end
    setStatus("found " .. #eggs .. " egg(s)", Color3.fromRGB(80, 220, 80))
    for _, egg in ipairs(eggs) do
        task.spawn(collectEgg, egg)
    end
end)

print("[SAE] Loaded.")
```