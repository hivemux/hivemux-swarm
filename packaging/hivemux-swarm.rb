# Homebrew formula for hivemux/homebrew-tap (Formula/hivemux-swarm.rb). Fill url + sha256 for each release:
#   curl -sL https://github.com/hivemux/hivemux-swarm/archive/refs/tags/vX.Y.Z.tar.gz | shasum -a 256
class HivemuxSwarm < Formula
  desc "Run Claude Code's tests, builds, dev servers and Docker on whichever Mac has room"
  homepage "https://hivemux.dev"
  url "https://github.com/hivemux/hivemux-swarm/archive/refs/tags/v0.1.0.tar.gz"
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
      Add a worker Mac (Remote Login on there), turn a project on, install the Claude Code hook:
        hivemux swarm add me@pc2.local
        cd ~/project/shop && hivemux swarm on
        hivemux swarm hook install
      `hivemux swarm` needs hivemux 0.1.105 or later; `hivemux-swarm` works with any.
    EOS
  end

  test do
    assert_match "hivemux swarm", shell_output("#{bin}/hivemux-swarm help")
  end
end
