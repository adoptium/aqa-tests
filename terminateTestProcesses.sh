#!/bin/sh

# Arg S1 : Unix current env.User

printWindowsDisplayDebug() {
  echo "Printing Windows display and session diagnostic info..."
  powershell -NoProfile -Command '
    $ErrorActionPreference = "Continue"

    # Attempt to redirect to physical console if running in an RDP or non-console session
    try {
      $sessId = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
      $sessName = $env:SESSIONNAME
      if ($sessId -gt 0 -and $sessName -ne "Console") {
        Write-Host "Attempting to redirect session $sessId ($sessName) to physical console..."
        $tsconOut = & "$env:SystemRoot\System32\tscon.exe" $sessId /dest:console 2>&1
        Write-Host "tscon output: $tsconOut"
        if ($LASTEXITCODE -ne 0) {
          Write-Host "Trying elevated tscon..."
          try {
            $p = Start-Process -FilePath "$env:SystemRoot\System32\tscon.exe" -ArgumentList "$sessId /dest:console" -Verb RunAs -Wait -PassThru -WindowStyle Hidden
            Write-Host "Elevated tscon exit code: $($p.ExitCode)"
          } catch {
            Write-Host "Elevated tscon error: $($_.Exception.Message)"
          }
        }
        Start-Sleep -Seconds 2
      }
    } catch {
      Write-Host "Error during session redirection: $($_.Exception.Message)"
    }

    try {
      Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue
      $screen = [System.Windows.Forms.Screen]::PrimaryScreen
      if ($screen) {
        Write-Host "Screen resolution: $($screen.Bounds.Width) x $($screen.Bounds.Height)"
      } else {
        Write-Host "Screen resolution: No primary screen found"
      }

      Write-Host "All Screens:"
      [System.Windows.Forms.Screen]::AllScreens | ForEach-Object {
        Write-Host "  Device: $($_.DeviceName) | Primary: $($_.Primary) | Bounds: $($_.Bounds.Width)x$($_.Bounds.Height) | WorkingArea: $($_.WorkingArea.Width)x$($_.WorkingArea.Height)"
      }
    } catch {
      Write-Host "Error retrieving screen info: $($_.Exception.Message)"
    }

    try {
      Write-Host "Environment & Session Info:"
      Write-Host "  UserInteractive: $([System.Environment]::UserInteractive)"
      Write-Host "  Process SessionId: $([System.Diagnostics.Process]::GetCurrentProcess().SessionId)"
      Write-Host "  Session Name: $($env:SESSIONNAME)"
      Write-Host "  User: $($env:USERDOMAIN)\$($env:USERNAME)"
    } catch {
      Write-Host "Error retrieving session info: $($_.Exception.Message)"
    }

    try {
      Write-Host "Display Adapters:"
      Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | Select-Object Name, Status, CurrentHorizontalResolution, CurrentVerticalResolution | Format-Table -AutoSize | Out-String | Write-Host
    } catch {}

    try {
      Write-Host "Active Sessions (qwinsta):"
      qwinsta
    } catch {}
  ' 2>&1 || true
}

# If Windows uses PowerShell
if [ "$OS" = "Windows_NT" ]; then
  echo "Windows machine, using powershell queries..."

  printWindowsDisplayDebug

  # Match anything that is most likely a test job or process related
  match_str="(CommandLine like '%java%jck%' or \
             CommandLine like '%jdkbinary%java%' or \
             CommandLine like '%java%javatest%' or \
             CommandLine like '%java%-Xfuture%' or \
             CommandLine like '%java%-Xverify:all%' or \
             CommandLine like '%jhsdb.exe%' or \
             CommandLine like '%jshell.exe%' or \
             CommandLine like '%rmid%' or \
             CommandLine like '%rmiregistry%' or \
             CommandLine like '%tnameserv%' or \
             CommandLine like '%notepad.exe%' or \
             CommandLine like '%make.exe%' or \
             CommandLine like '%8261518ModularAppTest.exe%')"

  # Ignore Jenkins agent and grep cmd
  ignore_str="not CommandLine like '%remoting.jar%' and \
              not CommandLine like '%agent.jar%' and \
              not CommandLine like '%grep%'"

  count=`powershell -c "(Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | measure).count" | tr -d "\\\\r"`

  if [ $count -gt 0 ]; then
      echo Windows rogue processes detected, attempting to stop them..
      
      # First pass: Terminate matching processes (newest first) to reduce respawn races
      echo "Pass 1: Terminating matching processes (newest first)..."
      powershell -c "Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | Sort-Object -Property CreationDate -Descending | ForEach-Object { \$procId = \$_.ProcessId; try { \$_.Terminate() } catch { Write-Host ('Terminate failed for PID {0}: {1}' -f \$procId, \$_.Exception.Message) } } | Out-Null"
      sleep 1
      
      # Retry up to 3 times to catch newly spawned processes
      for attempt in 1 2 3; do
        echo "Attempt $attempt: Checking for remaining processes..."
        powershell -c "Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}}"
        powershell -c "Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | ForEach-Object { \$procId = \$_.ProcessId; try { \$_.Terminate() } catch { Write-Host ('Terminate failed for PID {0}: {1}' -f \$procId, \$_.Exception.Message) } } | Out-Null"
        sleep 2
        count=`powershell -c "(Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | measure).count" | tr -d "\\\\r"`
        if [ $count -eq 0 ]; then
          break
        fi
      done
      
      # Final attempt: Force kill with taskkill for stubborn processes
      if [ $count -gt 0 ]; then
        echo "Standard termination failed, attempting force kill with taskkill..."
        powershell -c "Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | ForEach-Object { taskkill /PID \$_.ProcessId /T /F 2>&1 | Out-Null }"
        sleep 2
        count=`powershell -c "(Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | measure).count" | tr -d "\\\\r"`
      fi
      
      if [ $count -gt 0 ]; then
        echo "Cleanup failed, ${count} processes still remain..."
        # List remaining processes for debugging
        powershell -c "Get-WmiObject Win32_Process -Filter {${ignore_str} and ${match_str}} | Select-Object ProcessId,ProcessName,CommandLine"
        exit 127
      fi
      echo "Processes stopped successfully"
  else
      echo Woohoo - no rogue processes detected!
  fi
elif [ `uname` = "Darwin" ]; then
  echo "Mac type machine.. do not terminate any remaining processes as Orka mac VMs are not process isolated, see: https://github.com/adoptium/aqa-tests/issues/4964"
else
  echo "Unix type machine.."

  # Match anything that is most likely a jck test job or process related
  match_str="java.*jck|jdkbinary.*java|java.*javatest|java.*-Xfuture|X.*vfb|rmid|rmiregistry|tnameserv|make"

  # Ignore Jenkins agent and grep cmd
  ignore_str="remoting.jar|agent.jar|grep"

  if [ `uname` = "SunOS" ]; then
      PSCOMMAND="/usr/ucb/ps -uxww"
  else
      PSCOMMAND="ps -fu $1"
  fi

  LINUX_DOCKER_FILTER=""
  if [ `uname` = "Linux" ]; then
      if egrep "/docker/" /proc/1/cgroup >nul; then
          echo Running in a Linux docker container
      else
          echo Running on a Linux host
          # Filter any possible docker container processes by cgroup containing "/docker"
          PSCOMMAND="ps -o cgroup,pid,state,tname,time,command -u $1"
          LINUX_DOCKER_FILTER="| egrep -v '^[^[:space:]]+/docker'"
      fi
  fi

  if eval "$PSCOMMAND | egrep '${match_str}' | egrep -v '${ignore_str}' ${LINUX_DOCKER_FILTER}"; then
      echo Boooo - there are rogue processes kicking about
      echo Issuing a kill to all processes shown above
      eval "$PSCOMMAND | egrep '${match_str}' | egrep -v '${ignore_str}' ${LINUX_DOCKER_FILTER} | awk '{print \$2}' | xargs -n1 kill"
      echo Sleeping for 10 seconds...
      sleep 10
      if eval "$PSCOMMAND | egrep '${match_str}' | egrep -v '${ignore_str}' ${LINUX_DOCKER_FILTER}"; then
        echo Still processes left going to remove those with kill -KILL ...
        eval "$PSCOMMAND | egrep '${match_str}' | egrep -v '${ignore_str}' ${LINUX_DOCKER_FILTER} | awk '{print \$2}' | xargs -n1 kill -KILL"
        echo DONE - One final check ...
        if eval "$PSCOMMAND | egrep '${match_str}' | egrep -v '${ignore_str}' ${LINUX_DOCKER_FILTER}"; then
          echo "Cleanup failed, processes still remain..."
          exit 127
        fi
      fi
      echo "Processes stopped successfully"
  else
      echo Woohoo - no rogue processes detected!
  fi
fi

exit 0
