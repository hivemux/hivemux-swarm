# Homebrew formula for hivemux/homebrew-tap (Formula/hivemux-swarm.rb). Fill url + sha256 for each release:
#   curl -sL https://github.com/hivemux/hivemux-swarm/archive/refs/tags/vX.Y.Z.tar.gz | shasum -a 256
class HivemuxSwarm < Formula
  desc "Run Claude Code's tests, builds, dev servers and Docker on whichever Mac has room"
  homepage "https://hivemux.dev"
  url "https://github.com/hivemux/hivemux-swarm/archive/refs/tags/v0.1.4.tar.gz"
  sha256 "FILL_IN"
  license "MIT"
  head "https://github.com/hivemux/hivemux-swarm.git", branch: "main"

  depends_on :macos

  def install
    libexec.install "bin", "libexec", "lib", "agent", "share"
    bin.install_symlink libexec/"bin/hivemux-swarm"
  end

  def caveats
    <<~EOS
      Add a worker Mac (it needs only Remote Login), turn a project on, install the Claude Code hook:
        hivemux-swarm add              # waits for the worker: one line to paste there, --airdrop to send it
                                       # or, on the worker:  hivemux-swarm join
        cd ~/project/shop && hivemux-swarm on
        hivemux-swarm hook install
      With hivemux 0.1.105 or later installed, `hivemux swarm` works too.
    EOS
  end

  test do
    assert_match "run [--on NODE]", shell_output("#{bin}/hivemux-swarm help")
  end
end
